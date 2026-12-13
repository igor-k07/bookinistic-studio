"""Contracts between card review, imported attributes and the TS publication worker."""

import httpx
import pytest
from sqlalchemy import select

from backend.db.models import Alias, BookDetails, CategoryProfile, Item, ItemRawSnapshot, OzonAccount, OzonListing
from backend.db.search.text import normalize_search_text
from backend.services.dictionary_choices import manual_fields, store_selected_value
from backend.services.ozon_sync.dictionaries import write_dictionary
from backend.services.ozon_sync.types import DictionaryValue
from backend.tests.test_dictionaries import BK, DICTIONARY_SIZES, PUSHKIN, attributes
from backend.tests.test_media_api import studio
from backend.tests.upload_harness import IMPORT, INFO, POLL, PRODUCT, PROBE, UNARCHIVE, cabinet

SAMPLE = PROBE["step_4_1_create"]["request_payload"]["items"][0]
ATTRS = {row["id"]: row for row in SAMPLE["attributes"]}
VALUES = {entry["attribute_id"]: entry["sample_values"] for entry in DICTIONARY_SIZES}
SEARCH = "/v1/description-category/attribute/values/search"


async def empty(data):
    return httpx.Response(200, json={"result": []})


async def cache(session, pairs):
    await write_dictionary(session, {(*BK, key, row["id"]): DictionaryValue(row["value"], False, True)
                                     for key, row in pairs})


def sent(cabinet):
    return {entry["id"]: entry["values"] for entry in cabinet.bodies(IMPORT)[-1]["items"][0]["attributes"]}


async def test_publication_person_ids_constants_cover_paper_and_raw_overlay(cabinet):
    item_id = await cabinet.card(status="active", resolve=False)
    translator, illustrator = VALUES[112][0], VALUES[118][1]
    cover, paper = VALUES[9356][0], VALUES[10755][0]
    customs = VALUES[22232][0]
    other = VALUES[105][0]
    async with cabinet.factory.begin() as session:
        attributes(session, 105, 112, 118, 4182, 4191, 8857, 9356, 10755, 22232, 4051)
        await cache(session, [(105, PUSHKIN), (105, other), (112, translator), (118, illustrator),
                              (9356, cover), (10755, paper), (22232, customs)])
        book = await session.get(BookDetails, item_id)
        book.authors_json = [{"value": PUSHKIN["value"], "dictionary_value_id": other["id"]}, other["value"]]
        book.translators_json, book.illustrators_json = [translator["value"]], [illustrator["value"]]
        book.binding, book.pages = cover["value"], 456
        item = await session.get(Item, item_id)
        item.extra_attributes_json = {"10755": paper["value"], "22232": VALUES[22232][1]["value"]}
        profile = await session.get(CategoryProfile, "BK")
        profile.constants_json = {"22232": {"dictionary_value_id": customs["id"]}}
        profile.annotation_use_br = True
        session.add(ItemRawSnapshot(item_id=item_id, raw_ozon_payload={"attributes": {
            "id": PRODUCT, "description_category_id": BK[0], "type_id": BK[1],
            "attributes": [ATTRS[8857], ATTRS[105], ATTRS[4051]],
            "barcode": "unused", "stock": 10,
        }}))
    await cabinet.run(item_id)
    values = sent(cabinet)
    assert values[4182] == [{"value": PUSHKIN["value"] + ";" + other["value"]}]
    assert [row["dictionary_value_id"] for row in values[105]] == [PUSHKIN["id"], other["id"]]
    for aid, expected in ((112, translator), (118, illustrator), (9356, cover), (10755, paper), (22232, customs)):
        assert values[aid] == [{"value": expected["value"], "dictionary_value_id": expected["id"]}]
    assert values[8857] == ATTRS[8857]["values"] and values[4051] == [{"value": "456"}]
    assert values[4191] == [{"value": "Сюжет<br>Состояние: хорошее"}]
    payload = cabinet.bodies(IMPORT)[0]["items"][0]
    assert not payload.get("barcode") and "stock" not in payload
    item, _, _ = await cabinet.state(item_id)
    assert item.field_meta_json["dictionaries"]["fields"]["22232"]["values"][0]["reason"] == "constant"
    assert "\n" in item.annotation_final


@pytest.mark.parametrize("action", ["upload", "restore"])
async def test_publication_drops_old_snapshot_attributes_after_book_epoch_change(cabinet, action):
    item_id = await cabinet.card(status="archived" if action == "restore" else "active", resolve=False)
    book_type = next(row for row in VALUES[9236] if row["value"] == "Печатная книга")
    complex_attrs = [{"attributes": [ATTRS[7]]}]
    old_attributes = [ATTRS[7], ATTRS[8857], {"id": 9291, "complex_id": 0, "values": [{"value": "1"}]}]
    async with cabinet.factory.begin() as session:
        modern = attributes(session, 4180, 4081, 4184, 8857, 9236, category="BK_modern")
        profile = await session.get(CategoryProfile, "BK")
        profile.epoch_rules_json = {"ranges": [
            {"min_year": 2011, "ozon_category_id": modern[0], "ozon_type_id": modern[1]},
        ]}
        (await session.get(BookDetails, item_id)).year = 2015
        item = await session.get(Item, item_id)
        item.extra_attributes_json = {"9236": book_type["value"]}
        if action == "restore":
            # Catalog import also stores a local copy of the imported groups.
            item.extra_attributes_json = {**item.extra_attributes_json, "complex_attributes": complex_attrs}
        session.add(ItemRawSnapshot(item_id=item_id, raw_ozon_payload={"attributes": {
            "id": PRODUCT, "description_category_id": BK[0], "type_id": BK[1],
            "attributes": old_attributes, "complex_attributes": complex_attrs,
        }}))
        await write_dictionary(session, {
            (*modern, 9236, book_type["id"]): DictionaryValue(book_type["value"], False, True),
        })

    review = await cabinet.client.post(f"/api/dictionaries/{item_id}/resolve?account_id={cabinet.account}")
    assert review.is_success, review.text
    async with cabinet.factory.begin() as session:
        (await session.get(Item, item_id)).review_confirmed = True
    await cabinet.run(item_id, action)

    payload, = cabinet.bodies(IMPORT)[0]["items"]
    assert (payload["description_category_id"], payload["type_id"]) == modern
    outgoing = sent(cabinet)
    assert outgoing[9236] == [{"dictionary_value_id": book_type["id"], "value": book_type["value"]}]
    assert outgoing[4081] == [{"value": "2015"}]
    assert (outgoing.keys() & {7, 8857, 9291}, payload.get("complex_attributes")) == (set(), None)


@pytest.mark.parametrize("snapshot_type", ["current", "old", "missing"])
async def test_publication_keeps_only_schema_attributes_from_current_subtype(cabinet, snapshot_type):
    item_id = await cabinet.card(status="active", category_code="CD", resolve=False)
    film_title = {"id": 9322, "complex_id": 9321, "values": [{"value": SAMPLE["name"]}]}
    video_title = {"id": 21837, "complex_id": 100001, "values": [{"value": SAMPLE["name"]}]}
    valid_groups = [{"attributes": [film_title]}, {"attributes": [video_title]}]
    complex_attrs = [{"attributes": [film_title, ATTRS[7]]}, valid_groups[1], {"attributes": [ATTRS[7]]}]
    async with cabinet.factory.begin() as session:
        music = attributes(session, 4180, category="CD")
        film = attributes(session, 4180, 21837, 9322, category="CD_film")
        session.add(CategoryProfile(
            category_code="CD", sku_code="CD", display_name="Диски", ozon_category_id=music[0],
            ozon_type_id=music[1], subtype_profiles_json={"CD_film": {
                "ozon_category_id": film[0], "ozon_type_id": film[1],
            }},
        ))
        listing = await session.scalar(select(OzonListing))
        listing.ozon_category_id, listing.ozon_type_id = music
        item = await session.get(Item, item_id)
        item.extra_attributes_json = {"subtype": "CD_film"}
        details = {
            "id": PRODUCT, "description_category_id": film[0],
            "attributes": [ATTRS[7], film_title], "complex_attributes": complex_attrs,
        }
        if snapshot_type != "missing":
            details["type_id"] = film[1] if snapshot_type == "current" else music[1]
        if snapshot_type == "old":
            item.extra_attributes_json = {**item.extra_attributes_json, "complex_attributes": complex_attrs}
        session.add(ItemRawSnapshot(item_id=item_id, raw_ozon_payload={"attributes": details}))

    await cabinet.run(item_id)

    payload, = cabinet.bodies(IMPORT)[0]["items"]
    assert (payload["description_category_id"], payload["type_id"]) == film
    expected_groups = valid_groups if snapshot_type == "current" else None
    assert (set(sent(cabinet)), payload.get("complex_attributes")) == ({4180}, expected_groups)


@pytest.mark.parametrize("source", ["snapshot", "extra", "name_changed", "other_attribute", "other_pair"])
async def test_only_exact_imported_people_can_reuse_ids(cabinet, source):
    item_id = await cabinet.card(status="active", resolve=False)
    original = ATTRS[105]["values"][0]
    async with cabinet.factory.begin() as session:
        attributes(session, 105, 4182)
        book = await session.get(BookDetails, item_id)
        book.authors_json = [PUSHKIN["value"] if source == "name_changed" else original["value"]]
        if source == "extra":
            (await session.get(Item, item_id)).extra_attributes_json = {"105": [original]}
        else:
            details = {"id": PRODUCT, "description_category_id": 200001483 if source == "other_pair" else BK[0],
                       "type_id": BK[1], "attributes": [dict(ATTRS[105], id=112 if source == "other_attribute" else 105)]}
            session.add(ItemRawSnapshot(item_id=item_id, raw_ozon_payload={"attributes": details}))
    cabinet.replies[SEARCH] = empty
    await cabinet.run(item_id)
    if source in {"snapshot", "extra"}:
        assert sent(cabinet)[105] == [original] and SEARCH not in cabinet.paths
    else:
        assert 105 not in sent(cabinet) and SEARCH in cabinet.paths


@pytest.mark.parametrize("failure", ["network", "id", "field_only"])
async def test_value_rejection_invalidates_only_specific_choice(cabinet, failure):
    item_id = await cabinet.card(status="active", resolve=False)
    source, vid = PUSHKIN["value"], PUSHKIN["id"]
    key = (*BK, 105, normalize_search_text(source))
    async with cabinet.factory.begin() as session:
        attributes(session, 105)
        await cache(session, [(105, PUSHKIN)])
        (await session.get(BookDetails, item_id)).authors_json = [source]
        item = await session.get(Item, item_id)
        meta = dict(item.field_meta_json)
        store_selected_value(meta, item_id, cabinet.account, BK, 105, 0, source, vid)
        item.field_meta_json = meta
        session.add(Alias(ozon_category_id=BK[0], ozon_type_id=BK[1], attribute_id=105,
                          normalized_source_text=key[-1], resolved_text=source, dictionary_value_id=vid))

    async def offline(data):
        raise httpx.ConnectError("offline")

    if failure == "network":
        cabinet.replies[POLL] = offline
    else:
        cabinet.task_errors = [{"code": "attribute_invalid", "attribute_id": 105}]
        if failure == "id":
            cabinet.task_errors[0]["dictionary_value_id"] = vid
    await cabinet.run(item_id, expect="failed")
    assert sent(cabinet)[105][0]["dictionary_value_id"] == vid
    meta = (await cabinet.state(item_id))[0].field_meta_json
    async with cabinet.factory() as session:
        assert (await session.get(Alias, key)).is_stale is (failure == "id")
    choices = manual_fields(meta, item_id, cabinet.account, BK)
    if failure == "id":
        assert "dictionaries" not in meta and "0" not in choices["105"]
        cabinet.task_errors = []
        cabinet.replies[SEARCH] = empty
        await cabinet.run(item_id)
        assert SEARCH in cabinet.paths and 105 not in sent(cabinet)
    else:
        assert choices["105"]["0"]["dictionary_value_id"] == vid
        assert meta["dictionaries"]["fields"]["105"]["values"][0]["reason"] == "selected"


@pytest.mark.parametrize("action", ["restore", "upload"])
@pytest.mark.parametrize("problem", ["modern", "constant", "shop"])
async def test_red_gate_even_after_personal_confirmation(cabinet, action, problem):
    item_id = await cabinet.card(status="archived" if action == "restore" else "draft", resolve=False)
    async with cabinet.factory.begin() as session:
        profile = await session.get(CategoryProfile, "BK")
        account = await session.get(OzonAccount, cabinet.account)
        if problem == "modern":
            pair = attributes(session, 4180, 9236, category="BK_modern")
            listing = await session.scalar(select(OzonListing))
            listing.ozon_category_id, listing.ozon_type_id = pair
            profile.field_rules_json = {"9236": {"requirement": "optional"}}
        elif problem == "constant":
            attributes(session, 22232)
            profile.constants_json = {"22232": {"dictionary_value_id": -1}}
        else:
            profile.epoch_rules_json = {"field_rules_by_pair": {f"{BK[0]}:{BK[1]}": {
                "pages": {"requirement": "shop_required"},
            }}}
            account.profile_overrides_json = {"BK": {"field_rules_json": {"pages": {"required_at_intake": False}}}}
    await cabinet.client.post(f"/api/dictionaries/{item_id}/resolve?account_id={cabinet.account}")
    async with cabinet.factory.begin() as session:
        (await session.get(Item, item_id)).review_confirmed = True
    await cabinet.run(item_id, action, expect="failed")
    assert IMPORT not in cabinet.paths and UNARCHIVE not in cabinet.paths and INFO not in cabinet.paths
    _, listing, logs = await cabinet.state(item_id)
    assert not logs
    message = listing.last_error_json["message"]
    assert {"constant": "настройки профиля", "shop": "pages", "modern": "Тип книги"}[problem] in message


async def test_created_product_with_failed_postcheck_retries_as_update_without_template(cabinet):
    item_id = await cabinet.card()

    async def delayed_failure(data):
        result = cabinet.response(IMPORT, data)
        cabinet.product["statuses"]["status_failed"] = "validation"
        return httpx.Response(200, json=result)

    cabinet.replies[IMPORT] = delayed_failure
    await cabinet.run(item_id, expect="failed")
    item, listing, logs = await cabinet.state(item_id)
    assert listing.ozon_product_id == PRODUCT and not logs
    assert item.workflow_status == "error"
    cabinet.product["statuses"]["status_failed"] = ""
    cabinet.product["images"] = []
    cover = cabinet.product["primary_image"][0]
    del cabinet.replies[IMPORT]
    await cabinet.run(item_id)
    retry = cabinet.bodies(IMPORT)[1]["items"][0]
    assert retry["primary_image"] == cover and retry["images"] == []
