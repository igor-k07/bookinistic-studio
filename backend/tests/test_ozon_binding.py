"""Tests for Ozon category/type binding, attribute sync, allowed values, and compatibility checks (Step 9.10)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from backend.config import Settings
from backend.db.models import CategoryProfile, Item, OzonAccount, OzonCategoryAttribute, OzonDictionaryCache
from backend.services.ozon_binding import clear_tree_cache, flatten_category_tree
from backend.services.ozon_client import OzonClient
from backend.services.upload_payload import PublicationError, build_payload
from backend.tests.test_auth import client, login, settings  # noqa: F401

SAMPLES_DIR = Path(__file__).resolve().parents[2] / "docs" / "ozon-samples"


def _load_sample(name: str) -> dict:
    return json.loads((SAMPLES_DIR / name).read_text(encoding="utf-8"))


def _sample_tree() -> list[dict]:
    return [
        {
            "description_category_id": 200001482,
            "category_name": "Книги",
            "disabled": False,
            "children": [
                {
                    "description_category_id": 200001485,
                    "category_name": "Букинистические издания (1942-2010 гг.)",
                    "disabled": False,
                    "children": [
                        {"type_id": 971445087, "type_name": "Печатная книга", "disabled": False},
                        {"type_id": 971445088, "type_name": "Журнал", "disabled": False},
                    ],
                },
            ],
        },
        {
            "description_category_id": 46590429,
            "category_name": "Кино, музыка, видеоигры, софт",
            "disabled": False,
            "children": [
                {"type_id": 971888493, "type_name": "Пластинка виниловая", "disabled": False},
                {"type_id": 392547272, "type_name": "Музыкальный диск", "disabled": False},
                {"type_id": 392638730, "type_name": "Фильм", "disabled": False},
            ],
        },
        {
            "description_category_id": 9990001,
            "category_name": "Хобби и творчество",
            "disabled": False,
            "children": [
                {
                    "description_category_id": 9990002,
                    "category_name": "Коллекционирование",
                    "disabled": False,
                    "children": [
                        {"type_id": 8880001, "type_name": "Открытка почтовая", "disabled": False},
                        {"type_id": 8880002, "type_name": "Почтовая марка", "disabled": False},
                        {"type_id": 8880003, "type_name": "Архивный лот", "disabled": True},
                    ],
                },
                {
                    "description_category_id": 9990003,
                    "category_name": "Отключённая ветка",
                    "disabled": True,
                    "children": [
                        {"type_id": 8880004, "type_name": "Скрытый тип", "disabled": False},
                    ],
                },
            ],
        },
    ]


def _patch_ozon_client(monkeypatch: pytest.MonkeyPatch, handler):
    @asynccontextmanager
    async def fake_for_account(cls, account, settings):
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(base_url="https://api-seller.ozon.ru", transport=transport) as http:
            yield cls(http)

    monkeypatch.setattr(OzonClient, "for_account", classmethod(fake_for_account))


def _login_as(test_client: TestClient, app_settings: Settings, role: str = "admin") -> None:
    employees = test_client.get("/api/auth/employees").json()
    admin_id = employees[0]["id"]
    assert login(test_client, app_settings.app_pin, user_id=admin_id).is_success
    if role == "manager":
        created = test_client.post("/api/users", json={"name": "Менеджер"})
        assert created.status_code == 201
        res = test_client.post("/api/auth/login", json={"pin": app_settings.app_pin, "user_id": created.json()["id"]})
        assert res.status_code == 200


def _account_id(test_client: TestClient) -> int:
    accounts = test_client.get("/api/settings/accounts").json()
    return accounts[0]["id"]


def _run(coro):
    return asyncio.run(coro)


def test_flatten_category_tree_propagates_disabled_and_builds_paths():
    leaves = flatten_category_tree(_sample_tree())
    by_type = {item.type_id: item for item in leaves}
    assert by_type[8880001].description_category_id == 9990002
    assert by_type[8880001].path == "Хобби и творчество > Коллекционирование > Открытка почтовая"
    assert by_type[8880001].disabled is False
    assert by_type[8880003].disabled is True
    assert by_type[8880004].disabled is True


def test_category_types_search_cache_refresh_and_retry_after_failure(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
):
    clear_tree_cache()
    _login_as(client, settings, "admin")
    account_id = _account_id(client)

    calls = 0
    should_fail = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        assert request.url.path == "/v1/description-category/tree"
        calls += 1
        if should_fail:
            return httpx.Response(503, json={"message": "unavailable"})
        return httpx.Response(200, json={"result": _sample_tree()})

    _patch_ozon_client(monkeypatch, handler)

    # First call fails with 502 and does not cache the failure.
    fail_res = client.get(f"/api/settings/ozon/category-types?account_id={account_id}&q=открыт")
    assert fail_res.status_code == 502
    assert calls == 1

    # Retry succeeds and populates cache.
    should_fail = False
    ok_res = client.get(f"/api/settings/ozon/category-types?account_id={account_id}&q=открыт")
    assert ok_res.status_code == 200
    rows = ok_res.json()
    assert len(rows) == 1
    assert rows[0]["description_category_id"] == 9990002
    assert rows[0]["type_id"] == 8880001
    assert calls == 2

    # Second query uses memory cache (no extra Ozon request) and excludes disabled nodes.
    cached_res = client.get(f"/api/settings/ozon/category-types?account_id={account_id}&q=скрыт")
    assert cached_res.status_code == 200
    assert cached_res.json() == []
    assert calls == 2

    # Exact lookup by (description_category_id, type_id) works even for disabled entries.
    exact_res = client.get(
        f"/api/settings/ozon/category-types?account_id={account_id}&description_category_id=9990003&type_id=8880004"
    )
    assert exact_res.status_code == 200
    assert len(exact_res.json()) == 1
    assert exact_res.json()[0]["disabled"] is True

    # Explicit refresh=true calls Ozon again.
    refresh_res = client.get(f"/api/settings/ozon/category-types?account_id={account_id}&refresh=true&q=винил")
    assert refresh_res.status_code == 200
    assert refresh_res.json()[0]["type_id"] == 971888493
    assert calls == 3


def test_sync_attributes_from_ozon_sample_and_manager_forbidden(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
):
    vn_sample = _load_sample("01_attributes_VN.json")
    vn_attrs = vn_sample["api_call"]["response"]["result"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/description-category/attribute":
            return httpx.Response(200, json={"result": vn_attrs})
        if request.url.path == "/v1/description-category/attribute/values":
            return httpx.Response(200, json={
                "result": [{"id": 971888493, "value": "Пластинка виниловая", "picture": ""}],
                "has_next": False,
            })
        return httpx.Response(404)

    _patch_ozon_client(monkeypatch, handler)

    # Manager cannot sync attributes or check compatibility.
    _login_as(client, settings, "manager")
    account_id = _account_id(client)
    forbidden = client.post(f"/api/settings/ozon/attributes/46590429/971888493/sync?account_id={account_id}")
    assert forbidden.status_code == 403
    forbidden_compat = client.post(
        f"/api/settings/ozon/check-compatibility?account_id={account_id}",
        json={"ozon_category_id": 46590429, "ozon_type_id": 971888493},
    )
    assert forbidden_compat.status_code == 403

    # Admin syncs attributes for a fresh pair (9990002 / 8880001) using real VN schema shape.
    _login_as(client, settings, "admin")
    synced = client.post(f"/api/settings/ozon/attributes/9990002/8880001/sync?account_id={account_id}")
    assert synced.status_code == 200
    rows = synced.json()
    assert len(rows) == len(vn_attrs)
    assert rows[0]["is_required"] is True

    # Persisted locally and readable via GET /attributes.
    stored = client.get("/api/settings/attributes/9990002/8880001")
    assert stored.status_code == 200
    assert len(stored.json()) == len(vn_attrs)


def test_attribute_values_fetch_search_and_retry_on_ozon_failure(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
):
    _login_as(client, settings, "admin")
    account_id = _account_id(client)
    factory = client.app.state.session_factory

    async def seed():
        async with factory.begin() as session:
            session.add(OzonCategoryAttribute(
                ozon_category_id=9990002,
                ozon_type_id=8880001,
                attribute_id=55501,
                name="Материал открытки",
                attr_type="String",
                is_required=True,
                is_collection=False,
                max_value_count=1,
                is_aspect=False,
                category_dependent=True,
                attribute_complex_id=0,
                complex_is_collection=False,
                dictionary_id=77701,
            ))

    _run(seed())

    fail_once = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal fail_once
        if fail_once:
            fail_once = False
            return httpx.Response(503, json={"message": "temporary"})
        if request.url.path == "/v1/description-category/attribute/values":
            return httpx.Response(200, json={
                "result": [
                    {"id": 1001, "value": "Картон", "picture": ""},
                    {"id": 1002, "value": "Бумага мелованная", "picture": ""},
                ],
                "has_next": False,
            })
        if request.url.path == "/v1/description-category/attribute/values/search":
            return httpx.Response(200, json={
                "result": [{"id": 1003, "value": "Шёлк", "picture": ""}],
            })
        return httpx.Response(404)

    _patch_ozon_client(monkeypatch, handler)

    # First attempt fails with 502.
    err = client.get(f"/api/settings/ozon/attributes/9990002/8880001/55501/values?account_id={account_id}")
    assert err.status_code == 502

    # Retry loads values and caches them.
    ok = client.get(f"/api/settings/ozon/attributes/9990002/8880001/55501/values?account_id={account_id}")
    assert ok.status_code == 200
    body = ok.json()
    assert body["has_more"] is False
    assert [v["value"] for v in body["values"]] == ["Бумага мелованная", "Картон"]

    # Search by query finds remote values and caches them too.
    searched = client.get(
        f"/api/settings/ozon/attributes/9990002/8880001/55501/values?account_id={account_id}&q=шелк"
    )
    assert searched.status_code == 200
    assert any(v["dictionary_value_id"] == 1003 for v in searched.json()["values"])


def test_compatibility_check_and_save_guard_on_type_change(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
):
    _login_as(client, settings, "admin")
    account_id = _account_id(client)
    factory = client.app.state.session_factory

    async def seed():
        async with factory.begin() as session:
            session.add_all([
                OzonCategoryAttribute(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=8229,
                    name="Тип", attr_type="String", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=True,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=91565,
                ),
                OzonCategoryAttribute(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=23536,
                    name="Нужен код маркировки", attr_type="Boolean", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=False,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=0,
                ),
                OzonCategoryAttribute(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=22232,
                    name="ТН ВЭД", attr_type="String", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=True,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=91580,
                ),
                OzonDictionaryCache(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=22232,
                    dictionary_value_id=500001, value_text="4909000000 - Открытки",
                    normalized_text="4909000000 - открытки", used_in_shop=False, has_picture=False,
                ),
            ])

    _run(seed())

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "result": [{"id": 500001, "value": "4909000000 - Открытки", "picture": ""}],
            "has_next": False,
        })

    _patch_ozon_client(monkeypatch, handler)

    report = client.post(
        f"/api/settings/ozon/check-compatibility?account_id={account_id}",
        json={
            "ozon_category_id": 9990002,
            "ozon_type_id": 8880001,
            "constants_json": {
                "9300": {"dictionary_value_id": 111, "value": "CD"},
                "22232": {"dictionary_value_id": 999999, "value": "Старый ТН ВЭД"},
                "23536": "maybe",
            },
            "fallbacks_json": {},
            "field_rules_json": {
                "9300": {"requirement": "shop_required", "autofill": "auto", "hide_constant": False, "required_at_intake": False},
            },
            "verify_remote": True,
        },
    )
    assert report.status_code == 200
    issues = report.json()["issues"]
    codes = {(i["source"], i["attribute_id"], i["code"]) for i in issues}
    assert ("constant", 9300, "missing_attribute") in codes
    assert ("constant", 22232, "invalid_dictionary_value") in codes
    assert ("constant", 23536, "invalid_type") in codes
    assert ("field_rule", 9300, "missing_attribute") in codes

    # Saving a category with incompatible constants is rejected with 422.
    bad_create = client.post(
        "/api/settings/categories",
        json={
            "category_code": "POSTCARD",
            "display_name": "Открытки",
            "sku_code": "PC",
            "sku_min_digits": 4,
            "ozon_category_id": 9990002,
            "ozon_type_id": 8880001,
            "constants_json": {
                "22232": {"dictionary_value_id": 999999, "value": "Старый ТН ВЭД"},
                "23536": "false",
            },
        },
    )
    assert bad_create.status_code == 422

    # Saving with valid compatible constants succeeds, and BK/MG remain intact.
    good_create = client.post(
        "/api/settings/categories",
        json={
            "category_code": "POSTCARD",
            "display_name": "Открытки",
            "sku_code": "PC",
            "sku_min_digits": 4,
            "ozon_category_id": 9990002,
            "ozon_type_id": 8880001,
            "constants_json": {
                "22232": {"dictionary_value_id": 500001, "value": "4909000000 - Открытки"},
                "23536": "false",
            },
            "field_rules_json": {
                "price": {"requirement": "optional", "autofill": "auto", "hide_constant": False, "required_at_intake": True},
                "22232": {"requirement": "shop_required", "autofill": "auto", "hide_constant": True, "required_at_intake": False},
            },
        },
    )
    assert good_create.status_code == 201

    # Verify existing BK profile can still be saved without regression.
    categories = client.get("/api/settings/categories").json()
    bk = next(c for c in categories if c["category_code"] == "BK")
    bk_payload = {k: v for k, v in bk.items() if k != "category_code"}
    bk_save = client.put("/api/settings/categories/BK", json=bk_payload)
    assert bk_save.status_code == 200


def test_newly_bound_category_end_to_end_resolve_and_upload_payload(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
):
    _login_as(client, settings, "admin")
    account_id = _account_id(client)
    factory = client.app.state.session_factory

    async def seed():
        async with factory.begin() as session:
            session.add_all([
                OzonCategoryAttribute(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=8229,
                    name="Тип", attr_type="String", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=True,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=91565,
                ),
                OzonCategoryAttribute(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=22232,
                    name="ТН ВЭД", attr_type="String", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=True,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=91580,
                ),
                OzonCategoryAttribute(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=55501,
                    name="Материал открытки", attr_type="String", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=True,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=77701,
                ),
                OzonCategoryAttribute(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=23536,
                    name="Нужен код маркировки", attr_type="Boolean", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=False,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=0,
                ),
                OzonDictionaryCache(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=8229,
                    dictionary_value_id=8880001, value_text="Открытка почтовая",
                    normalized_text="открытка почтовая", used_in_shop=False, has_picture=False,
                ),
                OzonDictionaryCache(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=22232,
                    dictionary_value_id=500001, value_text="4909000000 - Открытки",
                    normalized_text="4909000000 - открытки", used_in_shop=False, has_picture=False,
                ),
            ])

    _run(seed())

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/description-category/attribute/values":
            return httpx.Response(200, json={
                "result": [{"id": 1001, "value": "Картон", "picture": ""}],
                "has_next": False,
            })
        return httpx.Response(200, json={"result": []})

    _patch_ozon_client(monkeypatch, handler)

    cat_res = client.post(
        "/api/settings/categories",
        json={
            "category_code": "POSTCARD",
            "display_name": "Открытки",
            "sku_code": "PC",
            "sku_min_digits": 4,
            "ozon_category_id": 9990002,
            "ozon_type_id": 8880001,
            "constants_json": {
                "22232": {"dictionary_value_id": 500001, "value": "4909000000 - Открытки"},
                "23536": "false",
            },
        },
    )
    assert cat_res.status_code == 201

    item_res = client.post("/api/items", json={"account_id": account_id, "category_code": "POSTCARD"})
    assert item_res.status_code == 201
    item = item_res.json()
    item_id = item["id"]

    patch_res = client.patch(
        f"/api/items/{item_id}?expected_account_id={account_id}",
        json={
            "base_version": item["version"],
            "dirty_fields": {
                "base_title": "Открытка Ленинград 1965",
                "price": 354,
                "length_mm": 150,
                "width_mm": 105,
                "height_mm": 2,
                "weight_g": 15,
            },
        },
    )
    assert patch_res.status_code == 200

    # Resolve dictionaries: 8229, 22232, 23536 are green, 55501 is red (required & missing).
    rev = client.post(f"/api/dictionaries/{item_id}/resolve?account_id={account_id}")
    assert rev.status_code == 200
    review = rev.json()["dictionaries"]
    assert review["status"] == "red"
    assert review["fields"]["8229"]["values"][0]["dictionary_value_id"] == 8880001
    assert review["fields"]["22232"]["values"][0]["reason"] == "constant"
    assert review["fields"]["23536"]["values"][0]["value"] == "false"
    assert review["fields"]["55501"]["required"] is True
    assert review["fields"]["55501"]["values"][0]["status"] == "red"

    # Empty-query dictionary search works for new non-COMPACT attribute 55501.
    browse = client.get(f"/api/dictionaries/{item_id}/search?account_id={account_id}&attribute_id=55501&q=")
    assert browse.status_code == 200
    assert browse.json()[0]["dictionary_value_id"] == 1001

    async def try_build():
        async with factory() as session:
            db_item = await session.scalar(
                select(Item).where(Item.id == item_id).options(selectinload(Item.book_details), selectinload(Item.listings))
            )
            listing = db_item.listings[0]
            profile = await session.get(CategoryProfile, "POSTCARD")
            account = await session.get(OzonAccount, account_id)
            return await build_payload(session, db_item, listing, profile, account, batch=False)

    # Attempt build_payload while 55501 is missing -> blocked, draft untouched.
    with pytest.raises(PublicationError, match="Материал открытки"):
        _run(try_build())

    # Select allowed value for 55501 and re-resolve.
    replace_res = client.post(
        f"/api/dictionaries/{item_id}/replace?account_id={account_id}",
        json={"version": rev.json()["version"], "attribute_id": 55501, "index": 0, "dictionary_value_id": 1001},
    )
    assert replace_res.status_code == 204
    rev2 = client.post(f"/api/dictionaries/{item_id}/resolve?account_id={account_id}")
    assert rev2.status_code == 200
    assert rev2.json()["dictionaries"]["status"] == "green"

    payload = _run(try_build())
    assert payload["description_category_id"] == 9990002
    assert payload["type_id"] == 8880001
    assert payload["price"] == "354"
    assert "stock" not in payload
    attrs_by_id = {row["id"]: row["values"] for row in payload["attributes"]}
    assert attrs_by_id[8229] == [{"dictionary_value_id": 8880001, "value": "Открытка почтовая"}]
    assert attrs_by_id[22232] == [{"dictionary_value_id": 500001, "value": "4909000000 - Открытки"}]
    assert attrs_by_id[55501] == [{"dictionary_value_id": 1001, "value": "Картон"}]
    assert attrs_by_id[23536] == [{"value": "false"}]


def test_save_bk_and_compatibility_with_partially_cached_giant_dictionary(
    client: TestClient, settings: Settings  # noqa: F811
):
    _login_as(client, settings, "admin")
    factory = client.app.state.session_factory

    async def seed_partial_caches():
        async with factory.begin() as session:
            session.add_all([
                # Partial cache for giant Brand (85) on BK without 126745801 ("Нет бренда").
                OzonDictionaryCache(
                    ozon_category_id=200001485,
                    ozon_type_id=971445087,
                    attribute_id=85,
                    dictionary_value_id=999111222,
                    value_text="АСТ",
                    normalized_text="аст",
                    used_in_shop=False,
                    has_picture=False,
                ),
                # Pair (100, 202) with a non-compact dictionary (55501) and a compact dictionary (22232)
                # that only has an imported used_in_shop=True row (not a full dictionary sync).
                OzonCategoryAttribute(
                    ozon_category_id=100, ozon_type_id=202, attribute_id=55501,
                    name="Материал", attr_type="String", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=True,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=77701,
                ),
                OzonCategoryAttribute(
                    ozon_category_id=100, ozon_type_id=202, attribute_id=22232,
                    name="ТН ВЭД", attr_type="String", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=True,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=91580,
                ),
                OzonDictionaryCache(
                    ozon_category_id=100, ozon_type_id=202, attribute_id=55501,
                    dictionary_value_id=1003, value_text="Шёлк", normalized_text="шелк",
                    used_in_shop=False, has_picture=False,
                ),
                OzonDictionaryCache(
                    ozon_category_id=100, ozon_type_id=202, attribute_id=22232,
                    dictionary_value_id=500001, value_text="4909000000", normalized_text="4909000000",
                    used_in_shop=True, has_picture=False,
                ),
            ])

    _run(seed_partial_caches())

    # 1) Updating BK must succeed (200) despite partial Brand (85) cache.
    categories = client.get("/api/settings/categories").json()
    bk = next(c for c in categories if c["category_code"] == "BK")
    bk_payload = {k: v for k, v in bk.items() if k != "category_code"}
    bk_payload["annotation_defect_warning"] = "Внимание: есть следы времени."
    bk_save = client.put("/api/settings/categories/BK", json=bk_payload)
    assert bk_save.status_code == 200, bk_save.text
    assert bk_save.json()["annotation_defect_warning"] == "Внимание: есть следы времени."

    # 2) Offline compatibility check (verify_remote=False) for giant Brand (85)
    # must return unverified_dictionary_value, not invalid_dictionary_value.
    bk_compat = client.post(
        "/api/settings/ozon/check-compatibility",
        json={
            "ozon_category_id": 200001485,
            "ozon_type_id": 971445087,
            "fallbacks_json": {"85": {"dictionary_value_id": 126745801}},
            "verify_remote": False,
        },
    )
    assert bk_compat.status_code == 200
    brand_issues = [i for i in bk_compat.json()["issues"] if i["attribute_id"] == 85]
    assert len(brand_issues) == 1
    assert brand_issues[0]["code"] == "unverified_dictionary_value"

    # 3) Non-compact dictionary (55501) and import-only compact cache (22232 with used_in_shop=True)
    # must not produce false 422 on save and must report unverified_dictionary_value offline.
    partial_compat = client.post(
        "/api/settings/ozon/check-compatibility",
        json={
            "ozon_category_id": 100,
            "ozon_type_id": 202,
            "constants_json": {
                "55501": {"dictionary_value_id": 1001, "value": "Картон"},
                "22232": {"dictionary_value_id": 500002, "value": "4901990000"},
            },
            "verify_remote": False,
        },
    )
    assert partial_compat.status_code == 200
    by_attr = {i["attribute_id"]: i["code"] for i in partial_compat.json()["issues"]}
    assert by_attr == {55501: "unverified_dictionary_value", 22232: "unverified_dictionary_value"}

    partial_create = client.post(
        "/api/settings/categories",
        json={
            "category_code": "PARTIAL",
            "display_name": "Частичный кэш",
            "sku_code": "PT",
            "sku_min_digits": 4,
            "ozon_category_id": 100,
            "ozon_type_id": 202,
            "constants_json": {
                "55501": {"dictionary_value_id": 1001, "value": "Картон"},
                "22232": {"dictionary_value_id": 500002, "value": "4901990000"},
            },
        },
    )
    assert partial_create.status_code == 201, partial_create.text

    # 4) Once compact dictionary 22232 has full-sync rows (used_in_shop=False),
    # offline check marks unknown ID as invalid_dictionary_value and save rejects it with 422.
    async def mark_compact_synced():
        async with factory.begin() as session:
            session.add(
                OzonDictionaryCache(
                    ozon_category_id=100, ozon_type_id=202, attribute_id=22232,
                    dictionary_value_id=500003, value_text="4911990000", normalized_text="4911990000",
                    used_in_shop=False, has_picture=False,
                )
            )

    _run(mark_compact_synced())

    synced_compat = client.post(
        "/api/settings/ozon/check-compatibility",
        json={
            "ozon_category_id": 100,
            "ozon_type_id": 202,
            "constants_json": {"22232": {"dictionary_value_id": 999999, "value": "Неизвестный"}},
            "verify_remote": False,
        },
    )
    assert synced_compat.status_code == 200
    assert synced_compat.json()["issues"][0]["code"] == "invalid_dictionary_value"

    synced_save = client.post(
        "/api/settings/categories",
        json={
            "category_code": "BADCOMPACT",
            "display_name": "Неверный компакт",
            "sku_code": "BC",
            "sku_min_digits": 4,
            "ozon_category_id": 100,
            "ozon_type_id": 202,
            "constants_json": {"22232": {"dictionary_value_id": 999999, "value": "Неизвестный"}},
        },
    )
    assert synced_save.status_code == 422


def test_save_rejects_orphaned_shop_required_numeric_field_rules(
    client: TestClient, settings: Settings  # noqa: F811
):
    _login_as(client, settings, "admin")
    factory = client.app.state.session_factory

    async def seed_pair():
        async with factory.begin() as session:
            session.add_all([
                OzonCategoryAttribute(
                    ozon_category_id=100, ozon_type_id=201, attribute_id=8229,
                    name="Тип", attr_type="String", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=True,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=91565,
                ),
                OzonCategoryAttribute(
                    ozon_category_id=100, ozon_type_id=201, attribute_id=23536,
                    name="Нужен код маркировки", attr_type="Boolean", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=False,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=0,
                ),
            ])

    _run(seed_pair())

    orphan_rule = {
        "requirement": "shop_required",
        "autofill": "auto",
        "hide_constant": False,
        "required_at_intake": False,
    }

    # Create with orphaned numeric shop_required key (plain and prefixed) -> 422.
    for key in ("5012", "extra_attributes_json.5012"):
        res = client.post(
            "/api/settings/categories",
            json={
                "category_code": "ORPHAN",
                "display_name": "Осиротевшее правило",
                "sku_code": "OR",
                "sku_min_digits": 4,
                "ozon_category_id": 100,
                "ozon_type_id": 201,
                "field_rules_json": {key: orphan_rule},
            },
        )
        assert res.status_code == 422, f"Expected 422 for key={key}, got {res.status_code}: {res.text}"

    # Create with valid attribute shop_required rule succeeds (201).
    created = client.post(
        "/api/settings/categories",
        json={
            "category_code": "VALIDRULE",
            "display_name": "Корректное правило",
            "sku_code": "VR",
            "sku_min_digits": 4,
            "ozon_category_id": 100,
            "ozon_type_id": 201,
            "field_rules_json": {
                "23536": orphan_rule,
                "price": orphan_rule,
            },
        },
    )
    assert created.status_code == 201, created.text
    payload = {k: v for k, v in created.json().items() if k != "category_code"}

    # Update adding orphaned shop_required rule (plain and prefixed) -> 422.
    for key in ("5012", "extra_attributes_json.5012"):
        bad_update = client.put(
            "/api/settings/categories/VALIDRULE",
            json={**payload, "field_rules_json": {key: orphan_rule}},
        )
        assert bad_update.status_code == 422, f"Expected 422 on PUT for key={key}, got {bad_update.status_code}"

    # Non-shop_required rule (e.g. optional with required_at_intake) is allowed.
    optional_update = client.put(
        "/api/settings/categories/VALIDRULE",
        json={
            **payload,
            "field_rules_json": {
                "5012": {
                    "requirement": "optional",
                    "autofill": "auto",
                    "hide_constant": False,
                    "required_at_intake": True,
                },
            },
        },
    )
    assert optional_update.status_code == 200, optional_update.text

    # Multi-epoch BK/MG and subtype CS/CD compatibility:
    categories = {c["category_code"]: c for c in client.get("/api/settings/categories").json()}

    # BK: 9236 exists in modern book epoch (200001483/971445087) -> allowed; 5012 absent in all -> 422.
    bk = {k: v for k, v in categories["BK"].items() if k != "category_code"}
    assert client.put(
        "/api/settings/categories/BK",
        json={**bk, "field_rules_json": {"9236": orphan_rule}},
    ).status_code == 200
    assert client.put(
        "/api/settings/categories/BK",
        json={**bk, "field_rules_json": {"5012": orphan_rule}},
    ).status_code == 422

    # CS: 9300 exists in media subtypes (not blank cassettes) -> allowed; 5012 absent in all -> 422.
    cs = {k: v for k, v in categories["CS"].items() if k != "category_code"}
    assert client.put(
        "/api/settings/categories/CS",
        json={**cs, "field_rules_json": {"9300": orphan_rule}},
    ).status_code == 200
    assert client.put(
        "/api/settings/categories/CS",
        json={**cs, "field_rules_json": {"5012": orphan_rule}},
    ).status_code == 422

    # MG and CD remain saveable without regressions.
    for code in ("MG", "CD"):
        prof = {k: v for k, v in categories[code].items() if k != "category_code"}
        assert client.put(f"/api/settings/categories/{code}", json=prof).status_code == 200


def test_list_attribute_values_filters_unrelated_cached_rows_on_search(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
):
    _login_as(client, settings, "admin")
    account_id = _account_id(client)
    factory = client.app.state.session_factory

    async def seed():
        async with factory.begin() as session:
            session.add_all([
                OzonCategoryAttribute(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=22232,
                    name="ТН ВЭД", attr_type="String", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=True,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=91580,
                ),
                OzonCategoryAttribute(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=55501,
                    name="Материал открытки", attr_type="String", is_required=True, is_collection=False,
                    max_value_count=1, is_aspect=False, category_dependent=True,
                    attribute_complex_id=0, complex_is_collection=False, dictionary_id=77701,
                ),
                OzonDictionaryCache(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=22232,
                    dictionary_value_id=500001, value_text="4909000000 - Открытки почтовые",
                    normalized_text="4909000000 - открытки почтовые", used_in_shop=False, has_picture=False,
                ),
                OzonDictionaryCache(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=22232,
                    dictionary_value_id=500002, value_text="2514000000 - Сланец",
                    normalized_text="2514000000 - сланец", used_in_shop=False, has_picture=False,
                ),
                OzonDictionaryCache(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=22232,
                    dictionary_value_id=500003, value_text="2918140000 - Кислота лимонная",
                    normalized_text="2918140000 - кислота лимонная", used_in_shop=False, has_picture=False,
                ),
                OzonDictionaryCache(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=55501,
                    dictionary_value_id=1001, value_text="Картон",
                    normalized_text="картон", used_in_shop=False, has_picture=False,
                ),
                OzonDictionaryCache(
                    ozon_category_id=9990002, ozon_type_id=8880001, attribute_id=55501,
                    dictionary_value_id=1002, value_text="Бумага мелованная",
                    normalized_text="бумага мелованная", used_in_shop=False, has_picture=False,
                ),
            ])

    _run(seed())

    remote_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        remote_calls.append(request.url.path)
        if request.url.path == "/v1/description-category/attribute/values":
            return httpx.Response(200, json={
                "result": [
                    {"id": 500001, "value": "4909000000 - Открытки почтовые", "picture": ""},
                    {"id": 500004, "value": "4909000000 - Карточки поздравительные", "picture": ""},
                ],
                "has_next": False,
            })
        if request.url.path == "/v1/description-category/attribute/values/search":
            return httpx.Response(200, json={
                "result": [{"id": 1003, "value": "Шёлк", "picture": ""}],
            })
        return httpx.Response(404)

    _patch_ozon_client(monkeypatch, handler)

    # 1) Compact dictionary (TN VED 22232): search "4909" must filter out unrelated cached rows.
    tnved = client.get(
        f"/api/settings/ozon/attributes/9990002/8880001/22232/values?account_id={account_id}&q=4909"
    )
    assert tnved.status_code == 200
    tnved_ids = [item["dictionary_value_id"] for item in tnved.json()["values"]]
    assert tnved_ids == [500001], f"Unexpected unrelated cached rows in TN VED search: {tnved.json()['values']}"

    # 2) Non-compact dictionary (55501): search "шелк" must not include unrelated cached rows ("Картон", "Бумага").
    material = client.get(
        f"/api/settings/ozon/attributes/9990002/8880001/55501/values?account_id={account_id}&q=шелк"
    )
    assert material.status_code == 200
    material_ids = [item["dictionary_value_id"] for item in material.json()["values"]]
    assert material_ids == [1003], f"Unexpected unrelated cached rows in non-compact search: {material.json()['values']}"

    # 3) Explicit refresh=true with empty query fetches fresh values from Ozon instead of stale cache.
    remote_calls.clear()
    refreshed = client.get(
        f"/api/settings/ozon/attributes/9990002/8880001/22232/values?account_id={account_id}&refresh=true"
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["from_cache"] is False
    assert "/v1/description-category/attribute/values" in remote_calls
    assert 500004 in [item["dictionary_value_id"] for item in refreshed.json()["values"]]
