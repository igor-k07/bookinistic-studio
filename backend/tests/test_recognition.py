"""Recognition through the upload/PATCH/queue entry points, with isolated network doubles."""

import json
import threading
from contextlib import asynccontextmanager
from io import BytesIO
from unittest.mock import AsyncMock

import httpx
import pytest
import zxingcpp
from PIL import Image
from sqlalchemy import select

from backend.config import PROJECT_ROOT
from backend.db.models import (
    BackgroundJob, BookDetails, CategoryProfile, Item, ItemIsbn, ItemRawSnapshot, OzonCategoryAttribute, OzonDictionaryCache, OzonListing,
)
from backend.services import media, recognition
from backend.services.ai_adapter import AiAdapter, RecognitionResult
from backend.services.isbn import isbn_forms
from backend.services.isbn_lookup import Lookup, Reference, external_lookup, google_books, open_library
from backend.services.worker import BackgroundWorker
from backend.tests.test_ai_adapter import _RESULT, _completion, ai_settings, mock_transport
from backend.tests.test_media_api import create_draft, login, picture, studio, upload


def barcode_png(code, *, scale=3):
    barcode = zxingcpp.create_barcode(code, zxingcpp.BarcodeFormat.EAN13)
    pixels = memoryview(barcode.to_image(scale=scale))
    height, width = pixels.shape
    image = Image.frombytes("L", (width, height), bytes(pixels))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_isbn_forms_and_non_book_prefix():
    assert isbn_forms("ISBN 0-8044-2957-X") == ("9780804429573", "080442957X")
    assert isbn_forms("978-0-8044-2957-3") == ("9780804429573", "080442957X")
    assert isbn_forms("9791090636071") == ("9791090636071",)
    assert not isbn_forms("9780306406158")
    assert not isbn_forms("1234567890128")


async def test_real_barcode_stays_with_its_photo_without_ai(studio, db_env, monkeypatch):
    client, settings, user, account = studio
    await login(client, settings, user)
    first, second = [await create_draft(client, account) for _ in range(2)]
    event_loop_thread = threading.get_ident()
    read = media.read_book_barcodes
    def off_loop(image):
        assert isinstance(image, Image.Image) and threading.get_ident() != event_loop_thread
        return read(image)
    monkeypatch.setattr(media, "read_book_barcodes", off_loop)
    codes = ["9780306406157", "9780804429573"]
    photos = [(await upload(client, first["id"], barcode_png(code))).json() for code in codes]
    await upload(client, first["id"], barcode_png("1234567890128"))
    async with db_env[1]() as session:
        rows = list(await session.scalars(select(ItemIsbn).order_by(ItemIsbn.id)))
        assert [(r.isbn_clean, r.is_primary, r.source) for r in rows] == [(codes[0], True, "barcode"), (codes[1], False, "barcode")]
        assert not await session.scalar(select(BackgroundJob.id))
    assert (await client.post(f"/api/photos/{photos[0]['id']}/move", json={"target_item_id": second["id"]})).is_success
    assert (await client.get(f"/api/items/{first['id']}")).json()["book_details"]["isbn_clean"] == codes[1]
    assert (await client.get(f"/api/items/{second['id']}")).json()["book_details"]["isbn_clean"] == codes[0]
    assert (await client.delete(f"/api/photos/{photos[0]['id']}")).is_success
    assert (await client.get(f"/api/items/{second['id']}")).json()["book_details"]["isbn_clean"] is None
    monkeypatch.setattr(media, "read_book_barcodes", lambda _: ["9780306406158"])
    await upload(client, second["id"], picture())
    assert "контрольная цифра" in (await client.get(f"/api/items/{second['id']}")).json()["field_meta_json"]["barcode"]["warnings"][0]


@pytest.fixture
async def pipeline(studio, db_env, monkeypatch):
    client, settings, user, account = studio
    await login(client, settings, user)
    draft = await create_draft(client, account)
    path = f"/api/items/{draft['id']}"
    worker = BackgroundWorker(db_env[1], settings=settings, handlers={"recognize_item": recognition.recognize_item})
    # Real values from the probe. The paginated response is the authoritative set in this test.
    fixture = json.loads((PROJECT_ROOT / "docs/ozon-samples/02_dictionary_sizes.json").read_text(encoding="utf-8"))
    group = next(row for row in fixture["dictionaries"] if row["attribute_id"] == 23273)
    direction_rows = group["sample_values"]
    async with db_env[1].begin() as session:
        session.add(OzonCategoryAttribute(ozon_category_id=200001485, ozon_type_id=971445087,
                                          attribute_id=23273, name="Направление", attr_type="String"))
    class Dictionary:
        async def dictionary_pages(self, cat, typ, attr):
            assert (cat, typ, attr) == (200001485, 971445087, 23273)
            yield direction_rows[:2]
            yield direction_rows[2:]
    @asynccontextmanager
    async def ozon(account, settings):
        assert account.is_test
        yield Dictionary()
    monkeypatch.setattr(recognition.OzonClient, "for_account", ozon)
    monkeypatch.setattr(recognition, "external_lookup", AsyncMock(return_value=Lookup()))
    return client, path, worker, direction_rows


async def run_job(worker):
    job = await worker.claim_next_job()
    assert job is not None
    await worker._execute_claimed_job(job)
    async with worker._session_factory() as session:
        return await session.get(BackgroundJob, job.id)


def answer(**changes):
    attrs = {**_RESULT["attributes"], **changes}
    return RecognitionResult.model_validate({**_RESULT, "attributes": attrs, "annotation_plot": "Сведения об издании",
                                             "warnings": ["Проверьте мелкий шрифт"]})


async def test_isbn_only_uses_local_names_and_database_priority(pipeline, db_env, monkeypatch):
    client, path, worker, directions = pipeline
    isbn = "9780306406157"
    async with db_env[1].begin() as session:
        local = Item(base_title="Локальное название", book_details=BookDetails(
            isbn_clean="0306406152", authors_json=["Первый", {"value": "Второй", "dictionary_value_id": 11}],
            translators_json=[{"value": "Переводчик"}], illustrators_json=["Иллюстратор"], year=1980,
        ), listings=[OzonListing(account_id=1, ozon_status="archived")])
        session.add(local)
    ext = AsyncMock(return_value=Lookup([Reference("Google Books", {"year": 1970, "publisher": "Издатель"})]))
    monkeypatch.setattr(recognition, "external_lookup", ext)
    ai = AsyncMock(return_value=answer(authors=["Лишнее имя"], pages=500))
    monkeypatch.setattr(AiAdapter, "recognize", ai)
    saved = await client.patch(path, json={"base_version": 1, "dirty_fields": {
        "isbn_formatted": isbn, "year": 1990, "price": 604,
    }})
    assert saved.is_success
    assert (await client.post(path + "/recognize")).status_code == 202
    job = await run_job(worker)
    assert job.status == "done", job.error_message
    result = (await client.get(path)).json()
    book = result["book_details"]
    assert book["authors_json"] == ["Первый", "Второй"]
    assert book["translators_json"] == ["Переводчик"] and book["illustrators_json"] == ["Иллюстратор"]
    assert (book["year"], book["pages"], book["publisher"]) == (1990, None, "Издатель")
    assert (await client.post(path + "/recognize")).status_code == 409
    assert result["price"] == 604 and result["base_title"] == "Локальное название"
    assert result["field_meta_json"]["recognition"]["matches"] == [{"item_id": local.id, "banner": "Найдено в архиве"}]
    assert result["field_meta_json"]["year"]["catalog_conflicts"][0]["value"] == 1980
    ai.assert_awaited_once()
    prompt, urls = ai.await_args.args
    assert not urls and all(row["value"] in prompt for row in directions)
    assert "Коллектив авторов" in prompt and "price" in prompt and "не додумывай" in prompt.lower()
    async with db_env[1]() as session:
        assert len(list(await session.scalars(select(OzonDictionaryCache)))) == len(directions)


async def test_isbn_only_repeat_checks_equivalent_forms_without_ai_on_miss(pipeline, db_env, monkeypatch):
    client, path, worker, _ = pipeline
    recognize_path = path + "/recognize"
    ai = AsyncMock(return_value=answer())
    monkeypatch.setattr(AiAdapter, "recognize", ai)

    saved = await client.patch(path, json={"base_version": 1, "dirty_fields": {"isbn_clean": "0306406152"}})
    assert saved.is_success
    assert (await client.post(recognize_path)).status_code == 202
    first_job = await run_job(worker)
    assert first_job.status == "done", first_job.error_message
    async with db_env[1]() as session:
        snapshot = await session.get(ItemRawSnapshot, first_job.item_id)
        assert snapshot.ai_raw_json is None
        assert snapshot.isbn_raw_json == {"isbn": "0306406152", "references": []}

    card = (await client.get(path)).json()
    changed = await client.patch(path, json={
        "base_version": card["version"], "dirty_fields": {"isbn_clean": "9780306406157"},
    })
    assert changed.is_success
    assert changed.json()["book_details"]["isbn_clean"] == "9780306406157"
    duplicate = await client.post(recognize_path)
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["reason"] == "already_recognized"
    jobs = await client.get("/api/jobs", params={"item_id": card["id"], "job_type": "recognize_item"})
    assert jobs.is_success
    assert [job["id"] for job in jobs.json()["items"]] == [first_job.id]

    repeated = await client.post(recognize_path, params={"repeat": "true"})
    assert repeated.status_code == 202
    assert repeated.json()["id"] != first_job.id
    assert (await run_job(worker)).status == "done"

    card = (await client.get(path)).json()
    changed = await client.patch(path, json={
        "base_version": card["version"], "dirty_fields": {"isbn_clean": "9780804429573"},
    })
    assert changed.is_success
    different = await client.post(recognize_path)
    assert different.status_code == 202
    assert different.json()["id"] != repeated.json()["id"]
    ai.assert_not_awaited()


async def test_isbn_only_reset_without_matches_preserves_texts_and_skips_ai(pipeline, monkeypatch):
    client, path, worker, _ = pipeline
    ai = AsyncMock(return_value=answer())
    monkeypatch.setattr(AiAdapter, "recognize", ai)
    assert (await client.patch(path, json={"base_version": 1, "dirty_fields": {
        "isbn_clean": "0306406152", "base_title": "Ручное название",
    }})).is_success
    assert (await client.post(path + "/recognize?mode=reset_texts")).status_code == 202

    job = await run_job(worker)
    assert job.status == "failed"
    assert "Для сброса текстов нужны фото или найденные по ISBN сведения" in job.error_message
    assert (await client.get(path)).json()["base_title"] == "Ручное название"
    ai.assert_not_awaited()


@pytest.mark.parametrize("notes", [None, "  ", "Дарственная надпись"])
async def test_annotation_prompt_includes_only_filled_defect_notes(pipeline, monkeypatch, notes):
    client, path, worker, _ = pipeline
    ai = AsyncMock(return_value=answer())
    monkeypatch.setattr(AiAdapter, "recognize", ai)
    assert (await client.patch(path, json={"base_version": 1, "dirty_fields": {
        "base_title": "Книга", "has_defect": True, "defect_chips_json": ["Пятна"], "defect_notes": notes,
    }})).is_success
    assert (await client.post(path + "/recognize?mode=annotation")).status_code == 202
    assert (await run_job(worker)).status == "done"

    ai.assert_awaited_once()
    prompt, images = ai.await_args.args
    context = json.loads(prompt.split("\n", 1)[1])
    expected = ["Пятна", notes] if notes and notes.strip() else ["Пятна"]
    assert context["карточка"]["дефекты"] == expected
    assert images == []


async def test_photo_merge_reset_and_annotation(pipeline, db_env, monkeypatch):
    client, path, worker, _ = pipeline
    item_id = path.rsplit("/", 1)[1]
    await upload(client, item_id, barcode_png("9780306406157"))
    monkeypatch.setattr(recognition, "external_lookup", AsyncMock(return_value=Lookup([
        Reference("OpenLibrary", {"year": 1998, "binding": "Мягкая", "publisher": "Каталог"}),
    ])))
    ai = AsyncMock(return_value=answer(year=1975, publisher="На титуле"))
    monkeypatch.setattr(AiAdapter, "recognize", ai)
    before = (await client.get(path)).json()
    await client.patch(path, json={"base_version": before["version"], "dirty_fields": {
        "publisher": "Ручное", "price": 704, "weight_g": 430, "base_title": "Моё название",
    }})
    await client.post(path + "/recognize")
    assert (await run_job(worker)).status == "done"
    first = (await client.get(path)).json()
    assert first["book_details"]["year"] == 1975 and first["book_details"]["binding"] == "Мягкая"
    assert first["book_details"]["publisher"] == "Ручное" and first["base_title"] == "Моё название"
    assert first["field_meta_json"]["publisher"]["worker_suggested"] == "На титуле"
    assert first["field_meta_json"]["year"]["catalog_conflicts"][0]["value"] == 1998
    assert len(ai.await_args.args[1]) == 1 and ai.await_args.args[1][0].startswith("data:image/jpeg;base64,")
    assert (await client.post(path + "/recognize")).status_code == 409
    await client.post(path + "/recognize?mode=reset_texts&repeat=true")
    fresh = (await client.get(path)).json()
    await client.patch(path, json={"base_version": fresh["version"], "dirty_fields": {"base_title": "После запуска"}})
    assert (await run_job(worker)).status == "done"
    reset = (await client.get(path)).json()
    assert reset["book_details"]["publisher"] == "На титуле" and reset["base_title"] == "После запуска"
    assert reset["price"] == 704 and reset["weight_g"] == 430
    assert set(reset["manual_locks_json"]) == {"base_title", "price", "weight_g"}
    ai.return_value = answer(year=2001).model_copy(update={"annotation_plot": "Обновлённая аннотация"})
    await client.post(path + "/recognize?mode=annotation")
    assert (await run_job(worker)).status == "done"
    final = (await client.get(path)).json()
    assert final["book_details"]["year"] == 1975
    assert final["annotation_plot"] == "Обновлённая аннотация" and not ai.await_args.args[1]


@pytest.mark.parametrize("mode", ["keep_manual", "reset_texts"])
async def test_repeat_preserves_evidence_from_same_photos_until_reset_or_photo_change(pipeline, monkeypatch, mode):
    client, path, worker, _ = pipeline
    item_id = path.rsplit("/", 1)[1]
    assert (await upload(client, item_id, barcode_png("9780306406157"))).is_success
    catalog = {"year": 1998, "authors_json": ["Автор из каталога"], "binding": "Мягкая"}
    external = AsyncMock(return_value=Lookup([Reference("Google Books", catalog)]))
    monkeypatch.setattr(recognition, "external_lookup", external)
    ai = AsyncMock(return_value=answer(year=1975, authors=["Автор с фото"], pages=128, print_run=5000))
    monkeypatch.setattr(AiAdapter, "recognize", ai)

    assert (await client.post(path + "/recognize")).status_code == 202
    assert (await run_job(worker)).status == "done"
    first = (await client.get(path)).json()
    assert first["book_details"]["year"] == 1975

    ai.return_value = answer(year=None, base_title=None, pages=144)
    external.return_value = Lookup([Reference("Google Books", {**catalog, "binding": "Твёрдая"})])
    assert (await client.post(path + "/recognize?mode=keep_manual&repeat=true")).status_code == 202
    assert (await run_job(worker)).status == "done"
    repeated = (await client.get(path)).json()
    book = repeated["book_details"]
    assert (book["year"], book["authors_json"], book["print_run"]) == (1975, ["Автор с фото"], 5000)
    assert (book["pages"], book["binding"]) == (144, "Твёрдая")
    assert repeated["base_title"] == first["base_title"]
    assert repeated["field_meta_json"]["year"]["catalog_conflicts"] == [{"source": "Google Books", "value": 1998}]
    assert repeated["field_meta_json"]["authors_json"]["catalog_conflicts"] == [
        {"source": "Google Books", "value": ["Автор из каталога"]},
    ]

    if mode == "keep_manual":
        assert (await upload(client, item_id, picture())).is_success
        response = await client.post(path + "/recognize?mode=keep_manual")
    else:
        response = await client.post(path + "/recognize?mode=reset_texts&repeat=true")
    assert response.status_code == 202
    assert (await run_job(worker)).status == "done"
    changed = (await client.get(path)).json()
    book = changed["book_details"]
    assert (book["year"], book["authors_json"], book["print_run"]) == (1998, ["Автор из каталога"], None)
    assert changed["base_title"] is None
    assert "catalog_conflicts" not in changed["field_meta_json"]["year"]


async def test_photo_change_during_catalog_outage_preserves_values_without_reassigning_photo_evidence(pipeline, monkeypatch):
    client, path, worker, _ = pipeline
    item_id = path.rsplit("/", 1)[1]
    assert (await upload(client, item_id, barcode_png("9780306406157"))).is_success
    ai = AsyncMock(return_value=answer(year=1975))
    monkeypatch.setattr(AiAdapter, "recognize", ai)
    external = AsyncMock(return_value=Lookup(warnings=["Google Books недоступен"]))
    monkeypatch.setattr(recognition, "external_lookup", external)

    assert (await client.post(path + "/recognize")).status_code == 202
    assert (await run_job(worker)).status == "done"

    assert (await upload(client, item_id, picture())).is_success
    ai.return_value = answer(year=None)
    assert (await client.post(path + "/recognize")).status_code == 202
    assert (await run_job(worker)).status == "done"
    assert (await client.get(path)).json()["book_details"]["year"] == 1975

    external.return_value = Lookup([Reference("Google Books", {"year": 1998})])
    assert (await client.post(path + "/recognize?repeat=true")).status_code == 202
    assert (await run_job(worker)).status == "done"
    assert (await client.get(path)).json()["book_details"]["year"] == 1998


async def test_cancelled_response_cannot_write_after_same_photo_returns(pipeline, db_env, monkeypatch):
    client, path, worker, _ = pipeline
    item_id = path.rsplit("/", 1)[1]
    data = picture()
    photo = (await upload(client, item_id, data)).json()
    async def delayed(*args, **kwargs):
        assert (await client.delete("/api/photos/" + photo["id"])).is_success
        assert (await upload(client, item_id, data)).is_success
        return answer(publisher="Устарело")
    monkeypatch.setattr(AiAdapter, "recognize", delayed)
    await client.post(path + "/recognize?mode=reset_texts")
    assert (await run_job(worker)).status == "cancelled"
    async with db_env[1]() as session:
        assert not await session.get(ItemRawSnapshot, item_id)
    final = (await client.get(path)).json()
    assert final["workflow_status"] == "draft" and final["book_details"] is None


async def test_provider_price_rejects_entire_reset_without_clearing_draft(pipeline, ai_settings, mock_transport):
    client, path, worker, _ = pipeline
    await client.patch(path, json={"base_version": 1, "dirty_fields": {
        "price": 804, "isbn_clean": "0306406152", "base_title": "До сбоя",
    }})
    worker._settings.ai_api_key = ai_settings.ai_api_key
    worker._settings.ai_base_url = ai_settings.ai_base_url
    await upload(client, path.rsplit("/", 1)[1], picture())
    mock_transport(lambda _: _completion({**_RESULT, "price": 1}))
    await client.post(path + "/recognize?mode=reset_texts")
    job = await run_job(worker)
    assert job.status == "failed" and "AiInvalidResponseError" in job.error_message
    final = (await client.get(path)).json()
    assert (final["workflow_status"], final["price"], final["base_title"]) == ("error", 804, "До сбоя")
    assert "base_title" in final["manual_locks_json"]


async def test_providers_match_edition_and_isolate_errors():
    isbn = "9780306406157"
    def respond(request):
        if request.url.host == "www.googleapis.com":
            assert request.url.params["q"] == f"isbn:{isbn}"
            return httpx.Response(200, json={"items": [
                {"volumeInfo": {"title": "Другая книга", "industryIdentifiers": [{"identifier": "9780804429573"}]}},
                {"volumeInfo": {"title": "Нужная книга", "industryIdentifiers": [{"identifier": "0306406152"}],
                                "pageCount": 84, "publishedDate": "1980-01"}},
            ]})
        return httpx.Response(200, json={"ISBN:" + isbn: {"authors": [{"name": "Автор"}], "publish_date": "April 1980"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        assert (await google_books(http, isbn)).fields == {"base_title": "Нужная книга", "year": 1980, "pages": 84}
        assert (await open_library(http, isbn)).fields == {"authors_json": ["Автор"], "year": 1980}
    async def unavailable(*args):
        raise httpx.ReadTimeout("offline")
    assert (await external_lookup(isbn, [unavailable])).warnings


@pytest.mark.parametrize(("category", "attr_id"), [("MG", 22405), ("VN", 102), ("CS", 9300), ("CD", 74)])
async def test_media_categories_accept_only_descriptive_schema_fields(pipeline, db_env, monkeypatch, category, attr_id):
    client, path, worker, _ = pipeline
    sample = json.loads((PROJECT_ROOT / f"docs/ozon-samples/01_attributes_{category}.json").read_text(encoding="utf-8"))
    cat_id, type_id = sample["description_category_id"], sample["type_id"]
    async with db_env[1].begin() as session:
        session.add(CategoryProfile(category_code=category, sku_code=category, display_name=category,
                                    ozon_category_id=cat_id, ozon_type_id=type_id))
        session.add(OzonCategoryAttribute(ozon_category_id=cat_id, ozon_type_id=type_id,
                                          attribute_id=attr_id, name="Атрибут", attr_type="String"))
    assert (await client.patch(path, json={"base_version": 1, "dirty_fields": {"category_code": category}})).is_success
    await upload(client, path.rsplit("/", 1)[1], picture())
    ai = AsyncMock(return_value=answer(media_attributes=[
        {"attribute_id": attr_id, "values": ["Значение с обложки"]},
        {"attribute_id": 4191, "values": ["Постороннее значение"]},
    ]))
    monkeypatch.setattr(AiAdapter, "recognize", ai)
    await client.post(path + "/recognize")
    job = await run_job(worker)
    assert job.status == "done", job.error_message
    card = (await client.get(path)).json()
    assert card["extra_attributes_json"] == {str(attr_id): [{"value": "Значение с обложки"}]}
    assert category in ai.await_args.args[0]
    if category != "MG":
        assert card["book_details"] is None


async def test_manual_isbn_change_invalidates_zero_photo_lookup(pipeline, monkeypatch):
    client, path, worker, _ = pipeline
    await client.patch(path, json={"base_version": 1, "dirty_fields": {"isbn_clean": "0306406152"}})
    monkeypatch.setattr(recognition, "external_lookup", AsyncMock(return_value=Lookup([
        Reference("OpenLibrary", {"base_title": "Первое издание"}),
    ])))
    async def delayed(*args, **kwargs):
        card = (await client.get(path)).json()
        changed = await client.patch(path, json={"base_version": card["version"], "dirty_fields": {"isbn_clean": "9780804429573"}})
        assert changed.is_success
        return answer()
    monkeypatch.setattr(AiAdapter, "recognize", delayed)
    await client.post(path + "/recognize")
    assert (await run_job(worker)).status == "cancelled"
    card = (await client.get(path)).json()
    assert card["workflow_status"] == "draft" and card["book_details"]["isbn_clean"] == "9780804429573"
    assert card["base_title"] is None


async def test_ocr_only_isbn_lookup_after_vision_and_multiple_codes(pipeline, db_env, monkeypatch):
    client, path, worker, _ = pipeline
    item_id = path.rsplit("/", 1)[1]
    await upload(client, item_id, picture())
    ext = AsyncMock(return_value=Lookup([Reference("OpenLibrary", {"publisher": "Издатель"})]))
    monkeypatch.setattr(recognition, "external_lookup", ext)
    ai = AsyncMock(return_value=answer().model_copy(update={"text_isbns": ["0-306-40615-2", "9780306406157", "9791090636071"]}))
    monkeypatch.setattr(AiAdapter, "recognize", ai)
    await client.post(path + "/recognize")
    assert (await run_job(worker)).status == "done"
    ai.assert_awaited_once()
    assert ext.await_count == 1 and ext.await_args.args == ("9780306406157",)
    async with db_env[1]() as session:
        isbns = list(await session.scalars(select(ItemIsbn).where(ItemIsbn.item_id == item_id)))
        assert {r.isbn_clean for r in isbns} == {"9780306406157", "9791090636071"}
        assert sum(r.is_primary for r in isbns) == 1
        snapshot = await session.get(ItemRawSnapshot, item_id)
        assert snapshot.isbn_raw_json["isbn"] == "0306406152"
    card = (await client.get(path)).json()
    assert card["book_details"]["publisher"] == "Издатель"
    assert all(r.isbn_clean not in card["annotation_final"] for r in isbns)


@pytest.mark.parametrize(("ocr_code", "move", "legacy"), [
    ("9780306406157", False, False),
    ("0-306-40615-2", True, False),
    ("0-306-40615-2", False, True),
])
async def test_barcode_preserves_ocr_isbn_after_title_photo_is_removed(
    pipeline, db_env, monkeypatch, ocr_code, move, legacy,
):
    client, path, worker, _ = pipeline
    item_id = path.rsplit("/", 1)[1]
    isbn = "9780306406157"
    title = await upload(client, item_id, picture())
    assert title.is_success
    ai = AsyncMock(side_effect=[answer().model_copy(update={"text_isbns": [ocr_code]}), answer()])
    monkeypatch.setattr(AiAdapter, "recognize", ai)
    external = AsyncMock(return_value=Lookup())
    monkeypatch.setattr(recognition, "external_lookup", external)

    assert (await client.post(path + "/recognize")).status_code == 202
    assert (await run_job(worker)).status == "done"
    async with db_env[1].begin() as session:
        row = await session.scalar(select(ItemIsbn).where(ItemIsbn.item_id == item_id))
        assert row.isbn_clean == isbn and row.is_primary and row.source == "ocr"
        reference = Item(isbns=[ItemIsbn(isbn_clean="0306406152", source="manual")])
        session.add(reference)

    barcode = await upload(client, item_id, barcode_png(isbn))
    assert barcode.is_success
    duplicate = await upload(client, item_id, barcode_png(isbn, scale=4))
    assert duplicate.is_success and duplicate.json()["id"] != barcode.json()["id"]
    assert (await client.delete(f"/api/photos/{title.json()['id']}")).is_success
    assert (await client.delete(f"/api/photos/{duplicate.json()['id']}")).is_success
    async with db_env[1].begin() as session:
        rows = list(await session.scalars(select(ItemIsbn).where(ItemIsbn.item_id == item_id)))
        assert [(row.isbn_clean, row.is_primary, row.source) for row in rows] == [(isbn, True, "barcode")]
        if legacy:
            rows[0].source = "ocr"  # Draft persisted before barcode evidence could update its source.
    external.reset_mock()
    external.return_value = Lookup([Reference("OpenLibrary", {"publisher": "Из каталога"})])

    assert (await client.post(path + "/recognize")).status_code == 202
    assert (await run_job(worker)).status == "done"
    external.assert_awaited_once_with(isbn, google_api_key=worker._settings.google_books_api_key)
    card = (await client.get(path)).json()
    assert card["book_details"]["isbn_clean"] == isbn
    assert card["book_details"]["publisher"] == "Из каталога"
    assert card["field_meta_json"]["recognition"]["matches"] == [{"item_id": reference.id, "banner": "Найдено в базе"}]
    async with db_env[1]() as session:
        rows = list(await session.scalars(select(ItemIsbn).where(ItemIsbn.item_id == item_id)))
        assert [(row.isbn_clean, row.is_primary, row.source) for row in rows] == [(isbn, True, "barcode")]

    photo_path = f"/api/photos/{barcode.json()['id']}"
    if move:
        target = await create_draft(client, card["listings"][0]["account_id"])
        assert (await client.post(photo_path + "/move", json={"target_item_id": target["id"]})).is_success
        target_card = (await client.get(f"/api/items/{target['id']}")).json()
        assert target_card["book_details"]["isbn_clean"] == isbn
    else:
        assert (await client.delete(photo_path)).is_success
    assert (await client.get(path)).json()["book_details"]["isbn_clean"] is None
    async with db_env[1]() as session:
        assert not await session.scalar(select(ItemIsbn).where(ItemIsbn.item_id == item_id))


async def test_manual_primary_and_other_barcode_isbns_survive_bundle_rerecognition(pipeline, db_env, monkeypatch):
    client, path, worker, _ = pipeline
    item_id = path.rsplit("/", 1)[1]
    first, second = "9780306406157", "9780804429573"
    manual = "080442957X"
    assert (await client.patch(path, json={"base_version": 1, "dirty_fields": {
        "is_bundle": True, "bundle_count": 2,
    }})).is_success
    title = await upload(client, item_id, picture())
    assert title.is_success
    ai = AsyncMock(side_effect=[answer().model_copy(update={"text_isbns": [first, second]}), answer()])
    monkeypatch.setattr(AiAdapter, "recognize", ai)
    assert (await client.post(path + "/recognize")).status_code == 202
    assert (await run_job(worker)).status == "done"

    assert (await upload(client, item_id, barcode_png(first))).is_success
    selected_photo = await upload(client, item_id, barcode_png(second))
    assert selected_photo.is_success
    card = (await client.get(path)).json()
    assert (await client.patch(path, json={"base_version": card["version"], "dirty_fields": {
        "isbn_clean": manual,
    }})).is_success
    expected = {(manual, True, "manual"), (first, False, "barcode")}
    async with db_env[1]() as session:
        rows = await session.scalars(select(ItemIsbn).where(ItemIsbn.item_id == item_id))
        assert {(row.isbn_clean, row.is_primary, row.source) for row in rows} == expected
    assert (await client.delete(f"/api/photos/{title.json()['id']}")).is_success
    assert (await client.post(path + "/recognize")).status_code == 202
    assert (await run_job(worker)).status == "done"
    assert (await client.delete(f"/api/photos/{selected_photo.json()['id']}")).is_success

    card = (await client.get(path)).json()
    assert card["book_details"]["isbn_clean"] == manual
    assert "isbn_clean" in card["manual_locks_json"]
    async with db_env[1]() as session:
        rows = await session.scalars(select(ItemIsbn).where(ItemIsbn.item_id == item_id))
        assert {(row.isbn_clean, row.is_primary, row.source) for row in rows} == expected
