"""Card-level dictionary review against recorded Ozon responses and a real SQLite DB."""

import json
import threading
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from backend.config import PROJECT_ROOT
from backend.db.models import (
    Alias, BookDetails, CategoryProfile, Item, OzonAccount, OzonCategoryAttribute, OzonDictionaryCache,
    OzonDictionaryMiss, User, utcnow,
)
from backend.db.search.text import normalize_search_text
from backend.services import dictionaries
from backend.services.dictionary_matching import Entry, automatic, rank_candidates, search_queries
from backend.services.item_patch import apply_worker_fields
from backend.services.ozon_client import OzonClient
from backend.services.ozon_sync.dictionaries import write_dictionary
from backend.services.ozon_sync.types import DictionaryValue
from backend.tests.test_media_api import create_draft, login, studio


def sample(name):
    return json.loads((PROJECT_ROOT / "docs" / "ozon-samples" / name).read_text(encoding="utf-8"))


PROBE = sample("02_dictionary_search.json")
BK = PROBE["description_category_id"], PROBE["type_id"]


def rows(group, query):
    return PROBE["search_probes"][group]["queries"][query]["response"]["result"]


PUSHKIN = rows("author", "fmt_initials")[0]
TWINS = rows("author", "yo_semenov_e")[:7]
DETGIZ = rows("publisher", "detgiz")[0]
BRAND = rows("brand", "detgiz")[0]
NO_BRAND = rows("brand", "no_brand")[0]
DICTIONARY_SIZES = sample("02_dictionary_sizes.json")["dictionaries"]
CUSTOMS_VALUES = next(
    d["sample_values"] for d in DICTIONARY_SIZES if d["attribute_id"] == 22232
)
BOOK_CUSTOMS = next(row for row in CUSTOMS_VALUES if row["id"] == 971398243)


@pytest.mark.parametrize(("attribute_id", "old_name", "new_name", "other_name"), [
    (23273, "Детектив", "Приключения", None),
    (4389, "Россия", "Не указана", "Китай"),
], ids=["direction", "country-list"])
async def test_replace_dictionary_value_keeps_old_text_resolution(card, attribute_id, old_name, new_name, other_name):
    client, factory, item_id, _, replies = card
    records = next(d["sample_values"] for d in DICTIONARY_SIZES if d["attribute_id"] == attribute_id)
    entries = {row["value"]: row for row in records}
    old, new = entries[old_name], entries[new_name]
    key = str(attribute_id)
    account = int(client.params["account_id"])
    control_id = (await create_draft(client, account))["id"]
    async with factory.begin() as session:
        attributes(session, attribute_id)
        if other_name:
            (await session.get(Item, item_id)).extra_attributes_json = {key: [
                {"value": other_name, "dictionary_value_id": entries[other_name]["id"]}, old_name,
            ]}
            (await session.get(Item, control_id)).extra_attributes_json = {key: [old_name]}
        else:
            session.add_all([BookDetails(item_id=item_id, genre=old_name), BookDetails(item_id=control_id, genre=old_name)])
    replies[attribute_id, None] = records
    search = await client.get(path(item_id, "search"), params={"attribute_id": attribute_id})
    assert search.status_code == 200 and new["id"] in {row["dictionary_value_id"] for row in search.json()}

    first = await resolve(client, item_id)
    assert values(first, attribute_id)[-1]["dictionary_value_id"] == old["id"]
    position = int(other_name is not None)
    body = {
        "version": first["version"], "attribute_id": attribute_id,
        "index": position, "dictionary_value_id": new["id"],
    }
    response = await client.post(path(item_id, "replace"), json=body)
    assert response.status_code == 204, response.text
    original, = values(await resolve(client, control_id), attribute_id)
    assert original["source"] == original["value"] == old_name
    assert original["dictionary_value_id"] == old["id"]

    async with factory() as session:
        item = await session.get(Item, item_id)
        scope = ":".join(map(str, (account, *BK)))
        choices = item.field_meta_json["dictionary_manual_choices"]["scopes"][scope]
        assert choices[key][str(position)] == {
            "source": new_name, "dictionary_value_id": new["id"], "reason": "selected",
        }
        assert "dictionaries" not in item.field_meta_json
    assert (await client.post(path(item_id, "replace"), json=body)).status_code == 409

    checked = await resolve(client, item_id, recheck=attribute_id)
    result = values(checked, attribute_id)
    assert [(entry["source"], entry["dictionary_value_id"]) for entry in result] == (
        [(other_name, entries[other_name]["id"])] if other_name else []
    ) + [(new_name, new["id"])]
    async with factory() as session:
        item = await session.get(Item, item_id)
        if other_name:
            assert item.extra_attributes_json[key] == [
                {"value": other_name, "dictionary_value_id": entries[other_name]["id"]}, new_name,
            ]
        else:
            assert (await session.get(BookDetails, item_id)).genre == new_name
        assert item.field_meta_json["dictionaries"] == checked["dictionaries"]
        assert await session.get(Alias, (*BK, attribute_id, normalize_search_text(old_name))) is None
        assert await session.get(Alias, (*BK, attribute_id, normalize_search_text(new_name))) is None


def attributes(session, *ids, category="BK"):
    schema = sample(f"01_attributes_{category}.json")
    pair = schema["description_category_id"], schema["type_id"]
    for aid in ids:
        a = next(a for a in schema["api_call"]["response"]["result"] if a["id"] == aid)
        session.add(OzonCategoryAttribute(
            ozon_category_id=pair[0], ozon_type_id=pair[1], attribute_id=aid, name=a["name"],
            attr_type=a["type"], is_required=a["is_required"], dictionary_id=a["dictionary_id"],
            is_collection=a["is_collection"], category_dependent=a["category_dependent"],
            attribute_complex_id=a["attribute_complex_id"],
        ))
    return pair


@pytest.fixture
async def card(studio, db_env, monkeypatch):
    client, settings, user, account = studio
    await login(client, settings, user)
    item_id = (await create_draft(client, account))["id"]
    requests, responses = [], {}

    async def respond(request):
        data = json.loads(request.content)
        requests.append(data)
        assert request.url.path.startswith("/v1/description-category/attribute/values")
        assert data["limit"] >= 50
        if request.url.path.endswith("/search"):
            assert len(data["value"]) >= 2
        reply = responses.get((data["attribute_id"], data.get("value")), [])
        if callable(reply):
            reply = await reply()
        if isinstance(reply, int):
            return httpx.Response(reply)
        return httpx.Response(200, json={"result": reply})

    @asynccontextmanager
    async def ozon(actual, settings):
        assert actual.id == account and actual.is_test
        async with httpx.AsyncClient(base_url="https://ozon.invalid", transport=httpx.MockTransport(respond)) as http:
            yield OzonClient(http)

    monkeypatch.setattr(OzonClient, "for_account", ozon)
    client.params = {"account_id": account}
    return client, db_env[1], item_id, requests, responses


def path(item, action="resolve"):
    return f"/api/dictionaries/{item}/{action}"


async def resolve(client, item, **params):
    response = await client.post(path(item), params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def test_selected_print_values_are_checked_in_the_card_dictionary(card):
    client, factory, item_id, _, responses = card
    print_values = {
        attribute_id: next(d["sample_values"] for d in DICTIONARY_SIZES if d["attribute_id"] == attribute_id)
        for attribute_id in (9356, 10755)
    }
    async with factory.begin() as session:
        attributes(session, *print_values)
    choices = {}
    for attribute_id, values in print_values.items():
        responses[attribute_id, None] = values
        response = await client.get(path(item_id, "search"), params={"attribute_id": attribute_id})
        assert response.status_code == 200
        selected = response.json()[0]
        choices[attribute_id] = {"value": selected["value"], "dictionary_value_id": selected["dictionary_value_id"]}
    alternative = next(row for row in print_values[9356] if row["id"] != choices[9356]["dictionary_value_id"])
    async with factory.begin() as session:
        session.add(Alias(
            ozon_category_id=BK[0], ozon_type_id=BK[1], attribute_id=9356,
            normalized_source_text=normalize_search_text(choices[9356]["value"]),
            dictionary_value_id=alternative["id"], resolved_text=alternative["value"], is_stale=False,
        ))
    item = (await client.get(f"/api/items/{item_id}")).json()
    response = await client.patch(f"/api/items/{item_id}", json={
        "base_version": item["version"],
        "dirty_fields": {
            "binding": choices[9356]["value"],
            "extra_attributes_json.9356": choices[9356],
            "extra_attributes_json.10755": {
                **choices[10755], "dictionary_value_id": choices[9356]["dictionary_value_id"],
            },
        },
    })
    assert response.status_code == 200, response.text
    review = (await resolve(client, item_id))["dictionaries"]["fields"]
    for attribute_id, selected in choices.items():
        decision, = review[str(attribute_id)]["values"]
        assert decision["value"] == selected["value"]
        assert decision["dictionary_value_id"] == selected["dictionary_value_id"]


def values(review, aid):
    return review["dictionaries"]["fields"][str(aid)]["values"]


@pytest.mark.parametrize("aid", [105, 112, 118, 102, 127])
@pytest.mark.parametrize("left,right", [
    ("Иванов А.В.", "Иванов П.С."), ("Иванов Александр Викторович", "Иванов Александр Пикторович"),
    ("Ю. В. Длиннофамильский", "Длиннофамильский Я. В."), ("Иванов А.В.", "Иванов Андрей Петрович"),
    ("Александр Дюма", "Олександр Дюма"),
])
def test_initials_override_high_similarity_and_shop_priority(aid, left, right):
    candidates = rank_candidates(aid, left, [Entry(PUSHKIN["id"], right, True, True)])
    assert candidates[0].initials_conflict
    assert automatic(candidates) is None


def test_normalization_and_thresholds():
    assert search_queries(105, "А.С. Пушкин") == ["Пушкин А. С."]
    assert search_queries(105, "П") == []
    assert search_queries(105, "Фёдоров А.") == ["Фёдоров А.", "Федоров А."]
    assert "Семёнов А." in search_queries(105, "Семенов А.")
    assert len(search_queries(7, "е" * 20)) == 7
    for name in ("А. С. Пушкин", "Александр Пушкин", "Александр Сергеевич Пушкин", "Pushkin A.S."):
        assert automatic(rank_candidates(105, name, [Entry(PUSHKIN["id"], PUSHKIN["value"])]))
    for letters, score in [(20, 95), (4, 75)]:
        ranked = rank_candidates(7, "a" * letters, [Entry(DETGIZ["id"], "a" * (letters - 1) + "b")])
        assert ranked[0].score == score
        assert bool(automatic(ranked)) == (score == 95)
    assert not rank_candidates(7, "абв", [Entry(DETGIZ["id"], "абг")])


async def test_coauthors_per_role_and_old_id_ignored(card, monkeypatch):
    client, factory, item_id, calls, replies = card
    loop_thread = threading.get_ident()
    rank = dictionaries.rank_candidates

    def off_loop(*args):
        assert threading.get_ident() != loop_thread
        return rank(*args)

    monkeypatch.setattr(dictionaries, "rank_candidates", off_loop)
    arkady, boris = rows("author", "strugatsky")[:2]
    async with factory.begin() as s:
        attributes(s, 105, 112, 118, 4182)
        item = await s.get(Item, item_id)
        item.field_meta_json = {"authors_json": {"human_version": 1}, "recognition": {"matches": []}}
        item.review_confirmed = True
        s.add(BookDetails(item_id=item_id, authors_json=[
            {"value": "А. С. Пушкин", "dictionary_value_id": boris["id"]}, arkady["value"], "  ",
        ], translators_json=[{"value": boris["value"]}], illustrators_json=["Пушкин А. С."]))
        await write_dictionary(s, {(*BK, 105, arkady["id"]): DictionaryValue(arkady["value"], None, True)})
    replies[105, "Пушкин А. С."] = [PUSHKIN]
    replies[112, boris["value"]] = [boris]
    replies[118, "Пушкин А. С."] = [PUSHKIN]
    result = await resolve(client, item_id)
    assert [v["dictionary_value_id"] for v in values(result, 105)] == [PUSHKIN["id"], arkady["id"]]
    assert values(result, 112)[0]["dictionary_value_id"] == boris["id"]
    assert values(result, 118)[0]["dictionary_value_id"] == PUSHKIN["id"]
    assert values(result, 4182)[0]["value"] == "А. С. Пушкин;" + arkady["value"]
    assert result["dictionaries"]["status"] == "green"
    assert [r["attribute_id"] for r in calls] == [105, 112, 118]
    async with factory() as s:
        item = await s.get(Item, item_id)
        assert item.field_meta_json["dictionaries"] == result["dictionaries"]
        assert item.field_meta_json["authors_json"]["human_version"] == 1
        assert item.field_meta_json["recognition"] == {"matches": []}
        assert not item.review_confirmed
    assert (await resolve(client, item_id))["version"] == result["version"]
    assert len(calls) == 3
    patch = await client.patch(f"/api/items/{item_id}", json={
        "base_version": result["version"], "dirty_fields": {"authors_json": ["Иванов А. В."]},
    })
    assert patch.status_code == 200 and "dictionaries" not in patch.json()["field_meta_json"]


@pytest.mark.parametrize("edit", ["patch", "locked_title", "worker"])
async def test_defect_edit_invalidates_review_if_ozon_title_changes(card, edit):
    client, factory, item_id, calls, _ = card
    async with factory.begin() as s:
        attributes(s, 4180, 105)
        s.add(BookDetails(item_id=item_id, authors_json=["Ю"]))
        profile = await s.get(CategoryProfile, "BK")
        profile.annotation_template = "{title}"
        profile.append_missing_attrs_to_annotation = True

    item_path = f"/api/items/{item_id}"
    title = "Хрестоматия"
    dirty_fields = {"base_title": title}
    locked_title = edit == "locked_title"
    if locked_title:
        dirty_fields["title"] = title
    saved = await client.patch(item_path, json={"base_version": 1, "dirty_fields": dirty_fields})
    assert saved.status_code == 200, saved.text
    assert saved.json()["title"] == title

    before = await resolve(client, item_id)
    review = before["dictionaries"]
    assert review["fields"]["4180"]["name"] == "Название"
    decision, = values(before, 4180)
    assert (decision["source"], decision["value"], decision["status"], decision["reason"]) == (
        title, title, "green", "text",
    )
    confirmed = await client.patch(item_path, json={
        "base_version": before["version"], "dirty_fields": {"review_confirmed": True},
    })
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["review_confirmed"] is True
    annotation = title + "\nАвтор: Ю"
    async with factory() as s:
        item = await s.get(Item, item_id)
        assert item.title == title and item.annotation_final == annotation
        assert item.field_meta_json["dictionaries"] == {**review, "annotation_suffix": "\nАвтор: Ю"}

    if edit == "worker":
        async with factory() as s:
            result = await apply_worker_fields(s, item_id, worker_fields={"has_defect": True})
            assert result.applied and result.written_fields == ["has_defect"]
        response = await client.get(item_path)
    else:
        response = await client.patch(item_path, json={
            "base_version": confirmed.json()["version"], "dirty_fields": {"has_defect": True},
        })
    assert response.status_code == 200, response.text
    after = response.json()
    expected_title = title if locked_title else "Хрестоматия (дефект)"
    assert after["has_defect"] is True
    assert after["title"] == expected_title
    assert ("title" in after["manual_locks_json"]) is locked_title
    if locked_title:
        assert after["field_meta_json"]["dictionaries"] == {**review, "annotation_suffix": "\nАвтор: Ю"}
    else:
        assert "dictionaries" not in after["field_meta_json"]
    assert after["annotation_final"] == (annotation if locked_title else expected_title)
    assert after["review_confirmed"] is locked_title

    async with factory() as s:
        item = await s.get(Item, item_id)
        assert item.title == after["title"] and item.annotation_final == after["annotation_final"]
        assert item.has_defect and item.review_confirmed is locked_title
        assert item.field_meta_json == after["field_meta_json"]

    resolved = await resolve(client, item_id)
    assert values(resolved, 4180)[0]["value"] == expected_title
    assert not calls


async def test_duplicates_shop_picture_and_id(card):
    client, factory, item, calls, _ = card
    async with factory.begin() as s:
        attributes(s, 105)
        s.add(BookDetails(item_id=item, authors_json=["Семёнов А."]))
        await write_dictionary(s, {(*BK, 105, row["id"]): DictionaryValue(row["value"], i in (0, 3, 4), i > 0)
                                   for i, row in enumerate(TWINS)})
    chosen = values(await resolve(client, item), 105)[0]
    assert chosen["dictionary_value_id"] == TWINS[3]["id"]
    async with factory.begin() as s:
        for i in (3, 4):
            (await s.get(OzonDictionaryCache, (*BK, 105, TWINS[i]["id"]))).has_picture = False
    assert values(await resolve(client, item), 105)[0]["dictionary_value_id"] == TWINS[1]["id"]
    assert not calls


async def test_separate_publisher_brand_and_new_epoch(card):
    client, factory, item, calls, replies = card
    async with factory.begin() as s:
        attributes(s, 7, 85)
        modern = attributes(s, 85, 4184, category="BK_modern")
        profile = await s.get(CategoryProfile, "BK")
        profile.epoch_rules_json = {"ranges": [{"min_year": 2011, "ozon_category_id": modern[0],
                                               "ozon_type_id": modern[1]}]}
        profile.fallbacks_json = {"4184": "978-5-0000-0000-0"}
        s.add(BookDetails(item_id=item, publisher="ДЕТГИЗ"))
    replies[7, "ДЕТГИЗ"] = [DETGIZ]
    replies[85, "ДЕТГИЗ"] = [BRAND]
    result = await resolve(client, item)
    assert values(result, 7)[0]["dictionary_value_id"] == DETGIZ["id"]
    assert values(result, 85)[0]["dictionary_value_id"] == BRAND["id"]
    assert DETGIZ["id"] != BRAND["id"]
    async with factory.begin() as s:
        (await s.get(BookDetails, item)).year = 2011
    replies.clear()
    result = await resolve(client, item)
    assert "7" not in result["dictionaries"]["fields"]
    assert values(result, 85)[0]["status"] == "red"
    assert values(result, 4184)[0]["status"] == "yellow"
    assert calls[-1]["description_category_id"] == modern[0]


async def test_namesake_and_fuzzy_results_require_choice(card):
    client, factory, item, _, replies = card
    async with factory.begin() as s:
        attributes(s, 105, 7)
        s.add(BookDetails(item_id=item, authors_json=["Иванов А.В."], publisher="ДЕТГИС"))
        await write_dictionary(s, {(*BK, 105, PUSHKIN["id"]): DictionaryValue("Иванов П.С.", True, True)})
    replies[7, "ДЕТГИС"] = [DETGIZ]
    review = await resolve(client, item)
    for aid in (7, 105):
        v = values(review, aid)[0]
        assert v["status"] == "yellow" and not v["dictionary_value_id"]
        assert len(v["candidates"]) == 1
    assert values(review, 105)[0]["candidates"][0]["initials_conflict"]
    assert 75 <= values(review, 7)[0]["candidates"][0]["score"] < 95
    async with factory() as s:
        assert await s.scalar(select(OzonDictionaryMiss)) is None


async def test_publisher_search_checks_yo_after_irrelevant_e_result(card):
    client, factory, item, calls, replies = card
    async with factory.begin() as s:
        attributes(s, 7)
        s.add(BookDetails(item_id=item, publisher="Елка"))
    replies[7, "Елка"] = [DETGIZ]
    exact = {**rows("publisher", "ast")[0], "value": "Ёлка"}
    replies[7, "Ёлка"] = [exact]

    review = await resolve(client, item)
    assert [(r["attribute_id"], r["value"]) for r in calls] == [(7, "Елка"), (7, "Ёлка")]
    decision = values(review, 7)[0]
    assert (decision["status"], decision["reason"], decision["dictionary_value_id"]) == (
        "green", "ozon", exact["id"],
    )
    async with factory() as s:
        saved = (await s.get(Item, item)).field_meta_json["dictionaries"]
        assert saved["fields"]["7"]["values"][0]["dictionary_value_id"] == exact["id"]
        assert (await s.get(OzonDictionaryCache, (*BK, 7, exact["id"]))).value_text == "Ёлка"
        assert await s.scalar(select(OzonDictionaryMiss)) is None


async def test_publisher_search_failure_on_yo_variant_is_not_a_miss(card):
    client, factory, item, calls, replies = card
    async with factory.begin() as s:
        attributes(s, 7)
        s.add(BookDetails(item_id=item, publisher="Елка"))
    replies[7, "Елка"] = [DETGIZ]

    async def unreachable():
        raise httpx.ConnectError("Ozon unreachable")

    replies[7, "Ёлка"] = unreachable
    response = await client.post(path(item))
    assert [(r["attribute_id"], r["value"]) for r in calls] == [(7, "Елка"), (7, "Ёлка")]
    assert response.status_code == 502
    async with factory() as s:
        assert await s.scalar(select(OzonDictionaryMiss)) is None


@pytest.fixture
async def manual_author_choice(card):
    client, factory, item_id, _, replies = card
    source = "Стругацкий А. Н."
    boris = rows("author", "strugatsky")[1]
    async with factory.begin() as s:
        attributes(s, 105, 4180)
        s.add(BookDetails(item_id=item_id, authors_json=[source]))
        item = await s.get(Item, item_id)
        item.base_title = item.title = "Хрестоматия"
    replies[105, source] = [boris]

    review = await resolve(client, item_id)
    conflict = values(review, 105)[0]
    assert review["dictionaries"]["status"] == conflict["status"] == "yellow"
    assert conflict["reason"] == "ambiguous" and conflict["dictionary_value_id"] is None
    assert conflict["candidates"][0]["initials_conflict"]
    assert conflict["candidates"][0]["dictionary_value_id"] == boris["id"]

    response = await client.post(path(item_id, "select"), json={
        "version": review["version"], "attribute_id": 105, "index": 0, "dictionary_value_id": boris["id"],
    })
    assert response.status_code == 200, response.text
    selected = response.json()
    choice = values(selected, 105)[0]
    assert choice["status"] == "green" and choice["reason"] == "manual"
    assert choice["dictionary_value_id"] == boris["id"]
    return selected, source, boris


@pytest.mark.parametrize("legacy", [False, True])
async def test_resolve_keeps_manual_author_despite_initials_conflict(card, manual_author_choice, legacy):
    client, factory, item_id, calls, _ = card
    selected, source, boris = manual_author_choice
    if legacy:
        async with factory.begin() as s:
            item = await s.get(Item, item_id)
            item.field_meta_json = {"dictionaries": item.field_meta_json["dictionaries"]}
    calls.clear()

    assert await resolve(client, item_id) == selected
    assert await resolve(client, item_id, recheck=105) == selected
    assert not calls
    async with factory() as s:
        item = await s.get(Item, item_id)
        assert item.version == selected["version"]
        assert item.field_meta_json["dictionaries"] == selected["dictionaries"]
        assert item.field_meta_json["dictionary_manual_choices"]["item_id"] == item_id
        assert (await s.get(BookDetails, item_id)).authors_json == [source]
        alias = await s.get(Alias, (*BK, 105, normalize_search_text(source)))
        assert alias.dictionary_value_id == boris["id"] and not alias.is_stale


@pytest.mark.parametrize("edit", ["patch", "worker", "legacy"])
async def test_manual_author_survives_title_review_invalidation(card, manual_author_choice, edit):
    client, factory, item_id, calls, _ = card
    selected, source, boris = manual_author_choice
    item_path = f"/api/items/{item_id}"
    confirmed = await client.patch(item_path, json={
        "base_version": selected["version"], "dirty_fields": {"review_confirmed": True},
    })
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["review_confirmed"]
    if edit == "legacy":
        async with factory.begin() as s:
            item = await s.get(Item, item_id)
            item.field_meta_json = {"dictionaries": item.field_meta_json["dictionaries"]}

    title = "Новая хрестоматия"
    if edit == "worker":
        async with factory() as s:
            merged = await apply_worker_fields(
                s, item_id, worker_fields={"base_title": title},
            )
            assert merged.applied and merged.written_fields == ["base_title"]
        response = await client.get(item_path)
    else:
        response = await client.patch(item_path, json={
            "base_version": confirmed.json()["version"], "dirty_fields": {"title": title},
        })
    assert response.status_code == 200, response.text
    after_edit = response.json()
    assert after_edit["title"] == title
    assert not after_edit["review_confirmed"]
    assert "dictionaries" not in after_edit["field_meta_json"]
    async with factory() as s:
        item = await s.get(Item, item_id)
        assert item.title == title and not item.review_confirmed
        assert item.field_meta_json == after_edit["field_meta_json"]
        choices = item.field_meta_json["dictionary_manual_choices"]
        assert choices["item_id"] == item_id
        scope = ":".join(map(str, (selected["dictionaries"]["account_id"], *BK)))
        assert choices["scopes"][scope]["105"]["0"] == {
            "source": source, "dictionary_value_id": boris["id"],
        }

    calls.clear()
    if edit == "worker":
        resolved = await resolve(client, item_id, recheck=105)
        assert await resolve(client, item_id) == resolved
    else:
        resolved = await resolve(client, item_id)
        assert await resolve(client, item_id, recheck=105) == resolved
    assert values(resolved, 4180)[0]["value"] == title
    assert values(resolved, 105) == values(selected, 105)
    assert not calls
    async with factory() as s:
        item = await s.get(Item, item_id)
        assert item.version == resolved["version"]
        assert item.field_meta_json["dictionaries"] == resolved["dictionaries"]
        assert (await s.get(BookDetails, item_id)).authors_json == [source]
        alias = await s.get(Alias, (*BK, 105, normalize_search_text(source)))
        assert alias.dictionary_value_id == boris["id"] and not alias.is_stale


@pytest.mark.parametrize(
    "change", ["source", "pair", "position", "attribute", "account", "stale", "alias", "other_card"],
)
async def test_resolve_does_not_reuse_manual_author_outside_scope(card, manual_author_choice, change):
    client, factory, item_id, calls, replies = card
    selected, source, boris = manual_author_choice
    edited = await client.patch(f"/api/items/{item_id}", json={
        "base_version": selected["version"], "dirty_fields": {"title": "Другое название"},
    })
    assert edited.status_code == 200 and "dictionaries" not in edited.json()["field_meta_json"]
    account_id = selected["dictionaries"]["account_id"]
    scope = (*BK, 105)
    index = 0
    expected_candidate = boris
    if change == "other_card":
        item_id = (await create_draft(client, account_id))["id"]

    async with factory.begin() as s:
        if change == "source":
            source = source.upper()  # The alias key stays the same, but the original text changed.
            (await s.get(BookDetails, item_id)).authors_json = [source]
        elif change == "position":
            (await s.get(BookDetails, item_id)).authors_json = [PUSHKIN["value"], source]
            replies[105, PUSHKIN["value"]] = [PUSHKIN]
            index = 1
        elif change == "pair":
            modern = attributes(s, 105, category="BK_modern")
            profile = await s.get(CategoryProfile, "BK")
            profile.epoch_rules_json = {"ranges": [{
                "min_year": 2011, "ozon_category_id": modern[0], "ozon_type_id": modern[1],
            }]}
            (await s.get(BookDetails, item_id)).year = 2011
            scope = (*modern, 105)
        elif change == "attribute":
            attributes(s, 112)
            (await s.get(BookDetails, item_id)).translators_json = [source]
            scope = (*BK, 112)
        elif change == "account":
            account = OzonAccount(
                code="TT", name="Второй локальный кабинет", is_test=True,
                client_id_env="OZON_TEST_CLIENT_ID", api_key_env="OZON_TEST_API_KEY",
            )
            s.add(account)
            await s.flush()
            account_id = account.id
        elif change == "stale":
            await dictionaries.mark_alias_stale(s, scope, source, boris["id"])
        elif change == "alias":
            expected_candidate = rows("author", "strugatsky")[2]
            alias = await s.get(Alias, (*scope, normalize_search_text(source)))
            alias.dictionary_value_id = expected_candidate["id"]
            alias.resolved_text = expected_candidate["value"]
        else:
            s.add(BookDetails(item_id=item_id, authors_json=[source]))
            # Even a copy of the saved choice belongs to the original card.
            (await s.get(Item, item_id)).field_meta_json = {
                "dictionary_manual_choices": edited.json()["field_meta_json"]["dictionary_manual_choices"],
            }
        if change in {"pair", "attribute"}:
            s.add(Alias(ozon_category_id=scope[0], ozon_type_id=scope[1], attribute_id=scope[2],
                        normalized_source_text=normalize_search_text(source), dictionary_value_id=boris["id"],
                        resolved_text=boris["value"]))

    if change == "account":
        moved = await client.post(f"/api/items/{item_id}/transfer", json={"target_account_id": account_id})
        assert moved.status_code == 200, moved.text

    calls.clear()
    result = await resolve(client, item_id, account_id=account_id)
    review = result["dictionaries"]
    assert review["account_id"] == account_id
    assert (review["ozon_category_id"], review["ozon_type_id"]) == scope[:2]
    decision = values(result, scope[2])[index]
    assert decision["source"] == source and decision["dictionary_value_id"] is None
    if change == "stale":
        assert decision["reason"] == "missing" and decision["skipped"]
        assert calls[0]["value"] == source
    else:
        assert decision["status"] == "yellow" and decision["reason"] == "ambiguous"
        assert decision["candidates"][0]["initials_conflict"]
        assert decision["candidates"][0]["dictionary_value_id"] == expected_candidate["id"]
    async with factory() as s:
        assert (await s.get(Item, item_id)).field_meta_json["dictionaries"] == review


@pytest.mark.parametrize("change", ["worker", "stale_alias"])
async def test_resolve_rejects_concurrent_changes_after_manual_reuse(card, manual_author_choice, change):
    client, factory, item_id, _, replies = card
    selected, source, boris = manual_author_choice
    async with factory.begin() as s:
        attributes(s, 112)
    patched = await client.patch(f"/api/items/{item_id}", json={
        "base_version": selected["version"], "dirty_fields": {"translators_json": ["А. С. Пушкин"]},
    })
    assert patched.status_code == 200, patched.text
    assert "dictionaries" not in patched.json()["field_meta_json"]

    async def change_during_lookup():
        if change == "worker":
            async with factory() as s:
                merged = await apply_worker_fields(s, item_id, worker_fields={"base_title": "Другое название"})
                assert merged.applied
        else:
            async with factory.begin() as s:
                await dictionaries.mark_alias_stale(s, (*BK, 105), source, boris["id"])
        return [PUSHKIN]

    replies[112, "Пушкин А. С."] = change_during_lookup
    response = await client.post(path(item_id))
    assert response.status_code == 409, response.text
    async with factory() as s:
        item = await s.get(Item, item_id)
        assert "dictionaries" not in item.field_meta_json
        assert item.field_meta_json["dictionary_manual_choices"] == (
            patched.json()["field_meta_json"]["dictionary_manual_choices"]
        )
        if change == "worker":
            assert item.title == "Другое название"
            assert item.version > patched.json()["version"]

    replies[112, "Пушкин А. С."] = [PUSHKIN]
    result = await resolve(client, item_id)
    if change == "worker":
        assert values(result, 4180)[0]["value"] == "Другое название"
        assert values(result, 105) == values(selected, 105)
    else:
        decision, = values(result, 105)
        assert decision["reason"] == "missing" and decision["dictionary_value_id"] is None


@pytest.mark.parametrize("change", ["stale", "new_id"])
async def test_resolve_rejects_concurrent_changes_to_automatic_alias(card, change):
    client, factory, item_id, calls, replies = card
    author, replacement = rows("author", "strugatsky")[:2]
    source = author["value"]
    scope = (*BK, 105)
    alias_key = (*scope, normalize_search_text(source))
    async with factory.begin() as s:
        attributes(s, 105, 112)
        s.add(BookDetails(item_id=item_id, authors_json=[source], translators_json=["А. С. Пушкин"]))
        s.add(Alias(ozon_category_id=scope[0], ozon_type_id=scope[1], attribute_id=scope[2],
                    normalized_source_text=alias_key[-1], dictionary_value_id=author["id"],
                    resolved_text=author["value"]))

    previous = await resolve(client, item_id)
    assert values(previous, 105)[0]["reason"] == "alias"
    assert values(previous, 105)[0]["dictionary_value_id"] == author["id"]
    assert values(previous, 112)[0]["dictionary_value_id"] is None
    calls.clear()

    async def change_during_translator_lookup():
        async with factory.begin() as s:
            if change == "stale":
                await dictionaries.mark_alias_stale(s, scope, source, author["id"])
            else:
                alias = await s.get(Alias, alias_key)
                alias.dictionary_value_id = replacement["id"]
                alias.resolved_text = replacement["value"]
        return [PUSHKIN]

    replies[112, "Пушкин А. С."] = change_during_translator_lookup
    response = await client.post(path(item_id), params={"recheck": 112})
    assert [call["attribute_id"] for call in calls] == [112]
    assert response.status_code == 409, response.text
    async with factory() as s:
        item = await s.get(Item, item_id)
        assert item.version == previous["version"]
        assert item.field_meta_json["dictionaries"] == previous["dictionaries"]


async def test_negative_cache_ttl_force_search_and_catalog_invalidation(card):
    client, factory, item, calls, replies = card
    async with factory.begin() as s:
        attributes(s, 7, 105)
        s.add(BookDetails(item_id=item, publisher="Елка", authors_json=["Я"]))
    replies[7, "Елка"] = [DETGIZ]
    key = (*BK, 7, "елка")
    expected = ["Елка", "Ёлка"]
    result = await resolve(client, item)
    assert values(result, 7)[0]["reason"] == "missing"
    assert values(result, 105)[0]["skipped"]
    assert [r["value"] for r in calls] == expected
    await resolve(client, item)
    assert [r["value"] for r in calls] == expected
    expired = utcnow() - timedelta(days=61)
    async with factory.begin() as s:
        assert await s.get(OzonDictionaryMiss, (*BK, 105, "я")) is None
        miss = await s.get(OzonDictionaryMiss, key)
        assert miss is not None
        miss.checked_at = expired
    await resolve(client, item)
    assert [r["value"] for r in calls] == expected * 2
    async with factory() as s:
        assert (await s.get(OzonDictionaryMiss, key)).checked_at > expired
    exact = {**rows("publisher", "ast")[0], "value": "Ёлка"}
    replies[7, "Ёлка"] = [exact]
    repeat = await resolve(client, item, recheck=7)
    assert [r["value"] for r in calls] == expected * 3
    assert values(repeat, 7)[0]["dictionary_value_id"] == exact["id"]
    async with factory.begin() as s:
        assert not await s.get(OzonDictionaryMiss, key)
        s.add(OzonDictionaryMiss(ozon_category_id=BK[0], ozon_type_id=BK[1], attribute_id=7,
                                 normalized_query=key[-1]))
        await s.flush()
        await write_dictionary(s, {(*BK, 7, exact["id"]): DictionaryValue(exact["value"], None, True)})
        assert not await s.get(OzonDictionaryMiss, key)


async def test_manual_search_select_and_alias_rejection(card):
    client, factory, item, calls, replies = card
    async with factory.begin() as s:
        attributes(s, 85, 7)
        s.add(BookDetails(item_id=item, publisher="ДГ"))
    result = await resolve(client, item)
    assert values(result, 85)[0]["status"] == "red"
    replies[85, "ДЕТГИЗ"] = [BRAND]
    search = await client.get(path(item, "search"), params={"q": "ДЕТГИЗ", "attribute_id": 85})
    assert search.json()[0]["dictionary_value_id"] == BRAND["id"]
    choice = dict(version=result["version"], index=0, attribute_id=7, dictionary_value_id=BRAND["id"])
    assert (await client.post(path(item, "select"), json=choice)).status_code == 422
    choice["attribute_id"] = 85
    selected = await client.post(path(item, "select"), json=choice)
    assert values(selected.json(), 85)[0]["reason"] == "manual"
    assert (await client.post(path(item, "select"), json=choice)).status_code == 409
    key = (*BK, 85, "дг")
    async with factory() as s:
        assert not await s.get(OzonDictionaryMiss, key)
        assert await s.get(OzonDictionaryMiss, (*BK, 7, "дг"))
    calls.clear()
    assert await resolve(client, item) == selected.json()
    # A new item sees the synonym before any cache candidate or network request.
    async with factory.begin() as s:
        account_id = result["dictionaries"]["account_id"]
        await write_dictionary(s, {(*BK, 85, rows("brand", "detgiz")[1]["id"]): DictionaryValue("ДГ", True, True)})
    other = await create_draft(client, account_id)
    async with factory.begin() as s:
        s.add(BookDetails(item_id=other["id"], publisher="ДГ"))
    via_alias = values(await resolve(client, other["id"]), 85)[0]
    assert via_alias["reason"] == "alias" and via_alias["dictionary_value_id"] == BRAND["id"]
    assert not calls
    async with factory.begin() as s:
        await s.delete(await s.get(OzonDictionaryCache, (*BK, 85, rows("brand", "detgiz")[1]["id"])))
        await dictionaries.mark_alias_stale(s, (*BK, 85), "ДГ", DETGIZ["id"])
        assert not (await s.get(Alias, key)).is_stale
        await dictionaries.mark_alias_stale(s, (*BK, 85), "ДГ", BRAND["id"])
        assert (await s.get(Alias, key)).is_stale
    replies[85, "ДГ"] = [BRAND]
    assert values(await resolve(client, item), 85)[0]["status"] == "red"
    assert calls[0]["value"] == "ДГ"


async def test_profile_fallback_optional_annotation_and_no_duplicate(card):
    client, factory, item, _, replies = card
    async with factory.begin() as s:
        attributes(s, 85, 105)
        s.add(BookDetails(item_id=item, authors_json=["Незнакомый", "Упомянутый", "Незнакомый"]))
        book = await s.get(Item, item)
        book.annotation_final = "Здесь уже упомянутый"
        profile = await s.get(CategoryProfile, "BK")
        profile.fallbacks_json = {"85": {"dictionary_value_id": NO_BRAND["id"]}}
    replies[85, NO_BRAND["value"]] = [NO_BRAND]
    review = await resolve(client, item)
    fallback = values(review, 85)[0]
    assert fallback["status"] == "yellow" and fallback["dictionary_value_id"] == NO_BRAND["id"]
    async with factory.begin() as s:
        assert (await s.get(Item, item)).annotation_final == "Здесь уже упомянутый"
        (await s.get(CategoryProfile, "BK")).append_missing_attrs_to_annotation = True
    await resolve(client, item)
    await resolve(client, item)
    async with factory.begin() as s:
        assert (await s.get(Item, item)).annotation_final == "Здесь уже упомянутый\nАвтор: Незнакомый"
        (await s.get(CategoryProfile, "BK")).append_missing_attrs_to_annotation = False
    await resolve(client, item)
    async with factory.begin() as s:
        book = await s.get(Item, item)
        assert book.annotation_final == "Здесь уже упомянутый"
        book.manual_locks_json = ["annotation_final"]
        (await s.get(CategoryProfile, "BK")).append_missing_attrs_to_annotation = True
    await resolve(client, item)
    async with factory() as s:
        assert (await s.get(Item, item)).annotation_final == "Здесь уже упомянутый"


async def test_configured_brand_rejects_publisher_id_without_downloading_large_dictionary(card):
    client, factory, item, calls, replies = card
    async with factory.begin() as s:
        attributes(s, 7, 85)
        (await s.get(CategoryProfile, "BK")).fallbacks_json = {
            "85": {"dictionary_value_id": DETGIZ["id"], "value": DETGIZ["value"]},
        }
        await write_dictionary(s, {(*BK, 7, DETGIZ["id"]): DictionaryValue(DETGIZ["value"], None, True)})
    replies[85, DETGIZ["value"]] = [BRAND]

    decision = values(await resolve(client, item), 85)[0]
    assert (decision["status"], decision["reason"], decision["dictionary_value_id"]) == ("red", "missing", None)
    assert [(r["attribute_id"], r["value"]) for r in calls] == [(85, "ДЕТГИЗ"), (85, "ДЁТГИЗ")]


@pytest.mark.parametrize(("stored", "constants", "overrides", "reason", "value"), [
    pytest.param(True, {"23536": "false"}, {}, "constant", "false", id="profile-constant"),
    pytest.param(True, {"23536": False}, {}, "constant", "false", id="boolean-constant"),
    pytest.param(False, {"23536": "false"}, {"23536": True}, "constant", "true", id="account-override"),
    pytest.param(None, {"23536": "false"}, {}, "constant", "false", id="empty-field"),
    pytest.param(True, {}, {}, "text", "true", id="no-constant"),
])
async def test_vinyl_marking_code_respects_effective_constant(card, stored, constants, overrides, reason, value):
    client, factory, _, calls, _ = card
    async with factory.begin() as s:
        pair = attributes(s, 23536, category="VN")
        s.add(CategoryProfile(
            category_code="VN", sku_code="VN", display_name="Винил", ozon_category_id=pair[0],
            ozon_type_id=pair[1], constants_json=constants,
        ))
        account = await s.get(OzonAccount, client.params["account_id"])
        account.profile_overrides_json = {"VN": {"constants_json": overrides}}
    response = await client.post("/api/items", json={"category_code": "VN", **client.params})
    assert response.status_code == 201, response.text
    draft = response.json()
    item_path = f"/api/items/{draft['id']}"
    expected_attributes = {} if stored is None else {"23536": stored}
    if stored is not None:
        response = await client.patch(item_path, json={
            "base_version": draft["version"], "dirty_fields": {"extra_attributes_json": expected_attributes},
        })
        assert response.status_code == 200, response.text

    review = await resolve(client, draft["id"])
    field = review["dictionaries"]["fields"]["23536"]
    assert field["name"] == "Нужен код маркировки"
    assert len(field["values"]) == 1
    decision = field["values"][0]
    assert (decision["status"], decision["reason"], decision["value"]) == ("green", reason, value)
    assert decision["dictionary_value_id"] is None
    assert not calls
    response = await client.get(item_path)
    assert response.status_code == 200, response.text
    card_attributes = response.json()["extra_attributes_json"]
    assert card_attributes == expected_attributes
    async with factory() as s:
        saved = await s.get(Item, draft["id"])
        assert saved.extra_attributes_json == expected_attributes
        if stored is not None:
            assert card_attributes["23536"] is saved.extra_attributes_json["23536"] is stored
        assert saved.field_meta_json["dictionaries"]["fields"]["23536"] == field


@pytest.mark.parametrize("foreign_scope", [None, "attribute", "pair"], ids=["cold-cache", "other-attribute", "other-pair"])
async def test_id_only_compact_constant_requires_exact_id_in_scope(card, foreign_scope):
    client, factory, item, calls, replies = card
    type_value = next(d["sample_values"][0] for d in DICTIONARY_SIZES if d["attribute_id"] == 8229)
    configured = type_value if foreign_scope == "attribute" else BOOK_CUSTOMS
    fallback = CUSTOMS_VALUES[0]
    async with factory.begin() as s:
        attributes(s, 22232)
        profile = await s.get(CategoryProfile, "BK")
        profile.constants_json = {"22232": {"dictionary_value_id": configured["id"]}}
        profile.fallbacks_json = {"22232": {"dictionary_value_id": fallback["id"]}}
        (await s.get(Item, item)).extra_attributes_json = {"22232": fallback["value"]}
        if foreign_scope:
            scope = (*BK, 8229) if foreign_scope == "attribute" else (*attributes(s, 22232, category="MG"), 22232)
            await write_dictionary(s, {
                (*scope, configured["id"]): DictionaryValue(configured["value"], None, True),
            })
        assert await s.get(OzonDictionaryCache, (*BK, 22232, configured["id"])) is None
    replies[22232, None] = [row for row in CUSTOMS_VALUES if row != configured or not foreign_scope]

    review = await resolve(client, item)
    decision = values(review, 22232)[0]
    if foreign_scope:
        assert review["dictionaries"]["status"] == "red"
        assert (decision["status"], decision["reason"], decision["dictionary_value_id"]) == (
            "red", "invalid_constant", None,
        )
        assert decision["value"] is None and not decision["skipped"]
    else:
        assert (decision["status"], decision["reason"], decision["dictionary_value_id"], decision["value"]) == (
            "green", "constant", configured["id"], configured["value"],
        )
        assert await resolve(client, item) == review
    assert [(r["description_category_id"], r["type_id"], r["attribute_id"], r["last_value_id"]) for r in calls] == [
        (*BK, 22232, 0),
    ]
    async with factory() as s:
        assert (await s.get(Item, item)).extra_attributes_json == {"22232": fallback["value"]}
        assert await s.scalar(select(OzonDictionaryMiss)) is None


async def test_fixed_dictionary_value_blocks_manual_choice(card):
    client, factory, item, calls, _ = card
    source, manual = CUSTOMS_VALUES[:2]
    async with factory.begin() as s:
        attributes(s, 22232)
        (await s.get(Item, item)).extra_attributes_json = {"22232": source["value"]}
        await write_dictionary(s, {
            (*BK, 22232, row["id"]): DictionaryValue(row["value"], None, True)
            for row in (source, manual, BOOK_CUSTOMS)
        })
    review = await resolve(client, item)
    choice = dict(version=review["version"], index=0, attribute_id=22232, dictionary_value_id=manual["id"])
    response = await client.post(path(item, "select"), json=choice)
    assert response.status_code == 200, response.text
    assert values(response.json(), 22232)[0]["reason"] == "manual"
    async with factory.begin() as s:
        (await s.get(CategoryProfile, "BK")).constants_json = {"22232": {"dictionary_value_id": BOOK_CUSTOMS["id"]}}

    choice.update(version=response.json()["version"], dictionary_value_id=source["id"])
    response = await client.post(path(item, "select"), json=choice)
    assert response.status_code == 422 and "константа" in response.json()["detail"]
    review = await resolve(client, item, recheck=22232)
    decision = values(review, 22232)[0]
    assert (decision["reason"], decision["dictionary_value_id"]) == ("constant", BOOK_CUSTOMS["id"])
    choice["version"] = review["version"]
    assert (await client.post(path(item, "select"), json=choice)).status_code == 422
    assert not calls
    async with factory() as s:
        alias = await s.get(Alias, (*BK, 22232, normalize_search_text(source["value"])))
        assert alias.dictionary_value_id == manual["id"]
        assert (await s.get(Item, item)).field_meta_json["dictionaries"] == review["dictionaries"]


@pytest.mark.parametrize("configured_in", ["profile", "account"])
async def test_id_only_compact_fallback_loads_current_pair(card, configured_in):
    client, factory, item, calls, replies = card
    async with factory.begin() as s:
        assert attributes(s, 22232) == (200001485, 971445087)
        assert await s.scalar(select(OzonDictionaryCache)) is None
        profile = await s.get(CategoryProfile, "BK")
        fallback = {"22232": {"dictionary_value_id": BOOK_CUSTOMS["id"]}}
        profile.fallbacks_json = fallback
        if configured_in == "account":
            profile.fallbacks_json = {"22232": {"dictionary_value_id": CUSTOMS_VALUES[0]["id"]}}
            account = await s.get(OzonAccount, client.params["account_id"])
            account.profile_overrides_json = {"BK": {"fallbacks_json": fallback}}
    replies[22232, None] = CUSTOMS_VALUES

    review = await resolve(client, item)
    decision = values(review, 22232)[0]
    assert review["dictionaries"]["status"] == "yellow"
    assert (decision["status"], decision["reason"]) == ("yellow", "fallback")
    assert (decision["dictionary_value_id"], decision["value"]) == (BOOK_CUSTOMS["id"], BOOK_CUSTOMS["value"])
    assert calls == [{
        "description_category_id": BK[0], "type_id": BK[1], "attribute_id": 22232,
        "language": "DEFAULT", "last_value_id": 0, "limit": 2000,
    }]
    async with factory() as s:
        assert (await s.get(Item, item)).field_meta_json["dictionaries"] == review["dictionaries"]
        cached = await s.get(OzonDictionaryCache, (*BK, 22232, BOOK_CUSTOMS["id"]))
        assert cached.value_text == BOOK_CUSTOMS["value"]
        assert await s.scalar(select(OzonDictionaryMiss)) is None
    assert await resolve(client, item) == review
    assert len(calls) == 1


@pytest.mark.parametrize("foreign_pair", [False, True], ids=["absent", "foreign-pair"])
async def test_id_only_compact_fallback_rejects_unconfirmed_id(card, foreign_pair):
    client, factory, item, calls, replies = card
    async with factory.begin() as s:
        attributes(s, 22232)
        (await s.get(CategoryProfile, "BK")).fallbacks_json = {"22232": {"dictionary_value_id": BOOK_CUSTOMS["id"]}}
        if foreign_pair:
            mg = attributes(s, 22232, category="MG")
            await write_dictionary(s, {
                (*mg, 22232, BOOK_CUSTOMS["id"]): DictionaryValue(BOOK_CUSTOMS["value"], None, True),
            })
    replies[22232, None] = [row for row in CUSTOMS_VALUES if row != BOOK_CUSTOMS]

    decision = values(await resolve(client, item), 22232)[0]
    assert (decision["status"], decision["reason"], decision["dictionary_value_id"]) == ("red", "missing", None)
    assert [(r["description_category_id"], r["type_id"], r["attribute_id"]) for r in calls] == [(*BK, 22232)]
    async with factory() as s:
        assert await s.get(OzonDictionaryCache, (*BK, 22232, BOOK_CUSTOMS["id"])) is None
        assert await s.scalar(select(OzonDictionaryMiss)) is None


@pytest.mark.parametrize("setting", ["fallbacks_json", "constants_json"])
async def test_configured_id_network_error_keeps_card_and_review(card, setting):
    client, factory, item, calls, replies = card
    known = CUSTOMS_VALUES[0]
    async with factory.begin() as s:
        attributes(s, 22232)
        profile = await s.get(CategoryProfile, "BK")
        setattr(profile, setting, {"22232": {"dictionary_value_id": known["id"]}})
        await write_dictionary(s, {(*BK, 22232, known["id"]): DictionaryValue(known["value"], None, True)})
        book = await s.get(Item, item)
        book.title = "Заполненная карточка"
        book.annotation_final = "Ручной текст"
        s.add(BookDetails(item_id=item, authors_json=[PUSHKIN["value"]]))
    review = await resolve(client, item)
    assert values(review, 22232)[0]["dictionary_value_id"] == known["id"]
    assert not calls
    async with factory.begin() as s:
        profile = await s.get(CategoryProfile, "BK")
        setattr(profile, setting, {"22232": {"dictionary_value_id": BOOK_CUSTOMS["id"]}})
    before = await client.get(f"/api/items/{item}")
    assert before.status_code == 200

    async def disconnect():
        raise httpx.ConnectError("Ozon is unavailable")

    replies[22232, None] = disconnect
    assert (await client.post(path(item))).status_code == 502
    assert [r["attribute_id"] for r in calls] == [22232]
    after = await client.get(f"/api/items/{item}")
    assert after.status_code == 200 and after.json() == before.json()
    async with factory() as s:
        book = await s.get(Item, item)
        assert book.field_meta_json["dictionaries"] == review["dictionaries"]
        assert book.version == review["version"]
        assert await s.get(OzonDictionaryCache, (*BK, 22232, BOOK_CUSTOMS["id"])) is None
        assert await s.scalar(select(OzonDictionaryMiss)) is None


async def test_remote_failure_is_not_a_miss_and_racing_patch_wins(card):
    client, factory, item, _, replies = card
    async with factory.begin() as s:
        attributes(s, 105, 4180)
        s.add(BookDetails(item_id=item, authors_json=["А. С. Пушкин"]))
    item_path = f"/api/items/{item}"
    saved = await client.patch(item_path, json={
        "base_version": 1, "dirty_fields": {"base_title": "Хрестоматия"},
    })
    assert saved.status_code == 200, saved.text

    replies[105, "Пушкин А. С."] = 500
    assert (await client.post(path(item))).status_code == 502
    async with factory() as s:
        assert not await s.scalar(select(OzonDictionaryMiss))

    replies[105, "Пушкин А. С."] = [PUSHKIN]
    before = await resolve(client, item)
    assert values(before, 4180)[0]["value"] == "Хрестоматия"

    async def edit():
        patch = await client.patch(item_path, json={
            "base_version": before["version"], "dirty_fields": {"has_defect": True},
        })
        assert patch.status_code == 200, patch.text
        assert patch.json()["title"] == "Хрестоматия (дефект)"
        assert "dictionaries" not in patch.json()["field_meta_json"]
        return [PUSHKIN]

    replies[105, "Пушкин А. С."] = edit
    assert (await client.post(path(item), params={"recheck": 105})).status_code == 409
    async with factory() as s:
        current = await s.get(Item, item)
        assert current.title == "Хрестоматия (дефект)"
        assert "dictionaries" not in current.field_meta_json


async def test_authentication_and_scope(studio):
    client, settings, user, account = studio
    assert (await client.post(path(uuid4()), params={"account_id": account})).status_code == 401
    await login(client, settings, user)
    item = (await create_draft(client, account))["id"]
    assert (await client.post(path(item), params={"account_id": account + 1})).status_code == 409
    assert (await client.post(path(uuid4()), params={"account_id": account})).status_code == 404
    assert (await client.get(path(item, "search"), params={
        "account_id": account, "attribute_id": 105, "q": "А",
    })).status_code == 422


async def test_compact_is_scoped_by_type_and_full_search_is_not_a_giant_download(card):
    client, factory, item, calls, replies = card
    directions = next(d for d in sample("02_dictionary_sizes.json")["dictionaries"] if d["attribute_id"] == 23273)
    direction = directions["sample_values"][0]
    async with factory.begin() as s:
        attributes(s, 23273)
        mg = attributes(s, 23273, category="MG")
        s.add(BookDetails(item_id=item, genre=direction["value"]))
        await write_dictionary(s, {(*mg, 23273, direction["id"]): DictionaryValue(direction["value"], True, True)})
    replies[23273, None] = directions["sample_values"]
    result = await resolve(client, item)
    assert values(result, 23273)[0]["dictionary_value_id"] == direction["id"]
    assert len(calls) == 1 and calls[0]["type_id"] == BK[1] and "last_value_id" in calls[0]
    async with factory() as s:
        cached = await s.get(OzonDictionaryCache, (*BK, 23273, direction["id"]))
        assert not cached.used_in_shop


async def test_film_subtype_and_dynamic_people(card):
    client, factory, item, calls, replies = card
    async with factory.begin() as s:
        cd = attributes(s, 102, category="CD")
        film = attributes(s, 127, category="CD_film")
        s.add(CategoryProfile(
            category_code="CD", sku_code="CD", display_name="Диски", ozon_category_id=cd[0], ozon_type_id=cd[1],
            subtype_profiles_json={"CD_film": {"ozon_category_id": film[0], "ozon_type_id": film[1]}},
        ))
        await s.flush()
        book = await s.get(Item, item)
        book.category_code = "CD"
        book.extra_attributes_json = {"subtype": "CD_film", "102": [PUSHKIN], "127": [{"value": "Пушкин А.С."}]}
    replies[127, "Пушкин А. С."] = [PUSHKIN]
    review = await resolve(client, item)
    assert list(review["dictionaries"]["fields"]) == ["127"]
    assert calls[0]["type_id"] == film[1]
    assert values(review, 127)[0]["dictionary_value_id"] == PUSHKIN["id"]


async def test_alias_cannot_override_initials_and_stale_id_cannot_win_from_cache(card):
    client, factory, item, calls, replies = card
    a, b = rows("author", "strugatsky")[:2]
    async with factory.begin() as s:
        attributes(s, 105)
        s.add(BookDetails(item_id=item, authors_json=[a["value"]]))
        s.add(Alias(ozon_category_id=BK[0], ozon_type_id=BK[1], attribute_id=105,
                    normalized_source_text=normalize_search_text(a["value"]),
                    dictionary_value_id=b["id"], resolved_text=b["value"]))
    candidate = values(await resolve(client, item), 105)[0]
    assert candidate["status"] == "yellow" and not candidate["dictionary_value_id"] and not calls
    async with factory.begin() as s:
        alias = await s.get(Alias, (*BK, 105, normalize_search_text(a["value"])))
        alias.dictionary_value_id = a["id"]
        alias.resolved_text = a["value"]
        alias.is_stale = True
        await write_dictionary(s, {(*BK, 105, a["id"]): DictionaryValue(a["value"], True, True)})
    replies[105, a["value"]] = [a]
    assert values(await resolve(client, item), 105)[0]["skipped"]
    assert calls


async def test_duplicate_live_results_and_unknown_picture_preserve_flags(card):
    client, factory, item, calls, replies = card
    async with factory.begin() as s:
        attributes(s, 105)
        s.add(BookDetails(item_id=item, authors_json=["Семенов А."]))
        await write_dictionary(s, {(*BK, 105, TWINS[4]["id"]): DictionaryValue(TWINS[4]["value"], True, True)})
    replies[105, "Семенов А."] = [{**r, "picture": "image"} for r in TWINS[:3]]
    replies[105, "Семёнов А."] = [
        {"id": TWINS[0]["id"], "value": "Семёнов А.", "picture": ""},
        {"id": TWINS[4]["id"], "value": "Семёнов А."},
    ]
    review = await resolve(client, item, recheck=105)
    assert values(review, 105)[0]["dictionary_value_id"] == TWINS[4]["id"]
    assert [r["value"] for r in calls] == ["Семенов А.", "Сёменов А.", "Семёнов А."]
    async with factory() as s:
        cached = await s.get(OzonDictionaryCache, (*BK, 105, TWINS[4]["id"]))
        assert cached.has_picture and cached.used_in_shop
        assert (await s.get(OzonDictionaryCache, (*BK, 105, TWINS[0]["id"]))).has_picture


async def test_book_type_required_only_for_modern_pair(card):
    client, factory, item, calls, replies = card
    products = sample("03_offer_id_check.json")["checks"]["v4_info_attributes_ALL"]["response"]["result"]
    schema = sample("01_attributes_BK_modern.json")
    modern = schema["description_category_id"], schema["type_id"]
    product = next(p for p in products if (p["description_category_id"], p["type_id"]) == modern)
    recorded = {a["id"]: a["values"][0] for a in product["attributes"]}
    required = {a["id"] for a in schema["api_call"]["response"]["result"] if a["is_required"]}
    # /values (8229, 9236) and /values/search (85), test cabinet, BK_modern, 2026-12-12.
    replies[9236, None] = [
        {"id": 15632816, "value": "Печатная книга"},
        {"id": 598418401, "value": "Печать по требованию"},
        {"id": 970681437, "value": "Second-hand книга"},
    ]
    async with factory.begin() as s:
        attributes(s, *required, 9236, category="BK_modern")
        attributes(s, 9236)
        antique = attributes(s, 9236, category="BK_antique")
        profile = await s.get(CategoryProfile, "BK")
        profile.epoch_rules_json = {
            "ranges": [
                {"max_year": 1941, "ozon_category_id": antique[0], "ozon_type_id": antique[1]},
                {"min_year": 2011, "ozon_category_id": modern[0], "ozon_type_id": modern[1]},
            ],
            "field_rules_by_pair": {f"{modern[0]}:{modern[1]}": {"9236": {"requirement": "shop_required"}}},
        }
        book = await s.get(Item, item)
        book.title = recorded[4180]["value"]
        book.extra_attributes_json = {"22232": recorded[22232]["value"]}
        s.add(BookDetails(item_id=item, year=2011, publisher="Нет бренда", genre=recorded[23273]["value"],
                          authors_json=[recorded[4182]["value"]], isbn_formatted=recorded[4184]["value"]))
        await write_dictionary(s, {
            (*modern, 8229, 971445087): DictionaryValue("Печатная книга", False, False),
            (*modern, 85, 126745801): DictionaryValue("Нет бренда", False, False),
            **{(*modern, aid, recorded[aid]["dictionary_value_id"]): DictionaryValue(
                recorded[aid]["value"], False, False,
            ) for aid in (22232, 23273)},
        })

    review = await resolve(client, item)
    fields = review["dictionaries"]["fields"]
    assert all(values(review, aid)[0]["status"] == "green" for aid in required)
    assert fields["9236"]["name"] == "Тип книги" and fields["9236"]["required"]
    missing = values(review, 9236)[0]
    assert missing["status"] == "red" and not missing["skipped"] and missing["dictionary_value_id"] is None
    assert review["dictionaries"]["status"] == "red"

    async def change(**dirty):
        nonlocal review
        response = await client.patch(f"/api/items/{item}", json={
            "base_version": review["version"], "dirty_fields": dirty,
        })
        assert response.status_code == 200, response.text
        review = await resolve(client, item)
        return review["dictionaries"]

    for year, pair in [(2010, BK), (1941, antique)]:
        result = await change(year=year)
        assert result["ozon_category_id"] == pair[0]
        assert result["status"] == "green" and "9236" not in result["fields"]
    assert (await change(year=2011))["status"] == "red"
    field = "extra_attributes_json.9236"
    assert (await change(**{field: "Неизвестный формат"}))["status"] != "green"
    assert (await change(**{field: recorded[9236]["value"]}))["status"] == "green"
    assert values(review, 9236)[0]["dictionary_value_id"] == recorded[9236]["dictionary_value_id"]
    foreign = next(d for d in DICTIONARY_SIZES if d["attribute_id"] == 9236)
    foreign_id = next(v["id"] for v in foreign["sample_values"] if v["value"] == "Букинистика")
    async with factory.begin() as s:
        (await s.get(CategoryProfile, "BK")).constants_json = {"9236": {"dictionary_value_id": foreign_id}}
    invalid = await resolve(client, item)
    assert invalid["dictionaries"]["status"] == "red"
    assert values(invalid, 9236)[0]["reason"] == "invalid_constant"
    assert calls and all((c["description_category_id"], c["type_id"]) == modern for c in calls)


async def test_account_intake_only_rule_preserves_modern_book_type_requirement(card, studio):
    client, factory, item, calls, _ = card
    async with factory.begin() as session:
        (await session.get(User, studio[2])).role = "admin"
        modern = attributes(session, 9236, category="BK_modern")
        profile = await session.get(CategoryProfile, "BK")
        profile.epoch_rules_json = {
            "ranges": [{"min_year": 2011, "ozon_category_id": modern[0], "ozon_type_id": modern[1]}],
            "field_rules_by_pair": {f"{modern[0]}:{modern[1]}": {"9236": {"requirement": "shop_required"}}},
        }
        session.add(BookDetails(item_id=item, year=2011))

    account_url = f"/api/settings/accounts/{client.params['account_id']}"

    async def save_rule(rule):
        saved = await client.put(account_url, json={
            "name": "Тестовый кабинет",
            "profile_overrides_json": {"BK": {"field_rules_json": {"9236": rule}}},
        })
        assert saved.is_success, saved.text
        return saved.json()["profile_overrides_json"]["BK"]["field_rules_json"]["9236"]

    for required_at_intake in (True, False):
        rule = {"required_at_intake": required_at_intake}
        saved = await save_rule(rule)

        review = (await resolve(client, item))["dictionaries"]
        field = review["fields"].get("9236")
        assert field is not None, review
        assert field["name"] == "Тип книги" and field["required"] is True
        decision, = field["values"]
        assert (decision["status"], decision["reason"], decision["skipped"]) == ("red", "missing", False)
        assert review["status"] == "red"
        accounts = await client.get("/api/settings/accounts")
        assert accounts.is_success, accounts.text
        assert saved == rule
        assert accounts.json()[0]["profile_overrides_json"]["BK"]["field_rules_json"]["9236"] == rule

    assert await save_rule({"level": "optional"}) == {"requirement": "optional"}
    optional = (await resolve(client, item))["dictionaries"]
    assert optional["status"] == "green" and "9236" not in optional["fields"]
    assert not calls


async def test_explicit_edition_epoch_refreshes_book_type_options_without_changing_year_or_autofilling(card):
    client, factory, item, calls, replies = card
    field_id = 9236
    probe = next(row for row in DICTIONARY_SIZES if row["attribute_id"] == field_id)
    book_types = probe["sample_values"]
    legacy = next(row for row in book_types if row["value"] == "Букинистика")
    modern_options = [row for row in book_types if row["id"] != legacy["id"]]
    already_used = modern_options[0]
    async with factory.begin() as session:
        old_pair = attributes(session, field_id)
        modern_pair = attributes(session, field_id, category="BK_modern")
        modern_target = dict(zip(("ozon_category_id", "ozon_type_id"), modern_pair))
        profile = await session.get(CategoryProfile, "BK")
        profile.epoch_rules_json = {
            "ranges": [{"min_year": 2011, **modern_target}],
            "field_rules_by_pair": {f"{modern_pair[0]}:{modern_pair[1]}": {"9236": {"requirement": "shop_required"}}},
        }
        session.add(BookDetails(item_id=item, year=1984))
        # Catalog import can seed one used value in a dictionary without downloading its options.
        await write_dictionary(session, {
            (*old_pair, field_id, legacy["id"]): DictionaryValue(legacy["value"], False, True),
            (*modern_pair, field_id, already_used["id"]): DictionaryValue(already_used["value"], False, True),
        })
    replies[field_id, None] = [legacy]
    request_params = {"attribute_id": field_id, "q": ""}
    original = await resolve(client, item)
    assert original["dictionaries"]["ozon_category_id"] == old_pair[0]
    options = await client.get(path(item, "search"), params=request_params)
    assert options.is_success, options.text
    assert [row["dictionary_value_id"] for row in options.json()] == [legacy["id"]]
    replies[field_id, None] = modern_options
    calls.clear()

    changed = await client.patch(f"/api/items/{item}", json={
        "base_version": original["version"],
        "dirty_fields": {"extra_attributes_json.edition_epoch": f"{modern_pair[0]}:{modern_pair[1]}"},
    })
    assert changed.is_success, changed.text
    assert changed.json()["book_details"]["year"] == 1984
    assert "dictionaries" not in changed.json()["field_meta_json"]

    modern = await resolve(client, item)
    assert modern["dictionaries"]["ozon_category_id"] == modern_pair[0]
    assert modern["dictionaries"]["fields"]["9236"]["required"]
    assert values(modern, field_id)[0]["reason"] == "missing"
    options = await client.get(path(item, "search"), params=request_params)
    assert options.is_success, options.text
    assert {row["dictionary_value_id"] for row in options.json()} == {
        row["id"] for row in modern_options
    }
    assert len(calls) == 1 and calls[0]["description_category_id"] == modern_pair[0]
    saved = await client.get(f"/api/items/{item}")
    assert saved.is_success, saved.text
    assert "9236" not in saved.json()["extra_attributes_json"]
    assert saved.json()["version"] == modern["version"]
