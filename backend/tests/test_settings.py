"""Settings permissions, seeded Ozon metadata, and the Excel reservation API."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from backend.api.settings import sku_checker
from backend.config import Settings
from backend.db.models import OzonAccount
from backend.services.sku.types import RemoteSkuMatch
from backend.tests.test_auth import client, login, settings

URL = "/api/settings"


def test_seeded_settings_and_access(client: TestClient, settings: Settings) -> None:
    assert client.get(f"{URL}/accounts").status_code == 401
    assert login(client, settings.app_pin).is_success
    response = client.get(f"{URL}/accounts")
    assert response.headers["cache-control"] == "no-store"
    account, = response.json()
    assert account["code"] == "TS"
    assert account["old_price_markup_pct"] == 20
    assert account["is_test"]
    assert account["credential_slot"] == "test"
    assert "client_id_env" not in account and "api_key_env" not in account
    assert account["vat_rate"] == "0"
    assert account["auto_action_enabled"] == "DISABLED"
    assert account["auto_generate_barcode"] is False
    assert [account[key] for key in (
        "old_price_min_diff_rub", "old_price_min_discount_pct", "old_price_high_min_diff_rub",
    )] == [21, 5, 501]

    categories = {row["category_code"]: row for row in client.get(f"{URL}/categories").json()}
    assert set(categories) == {"BK", "MG", "VN", "CS", "CD"}
    assert categories["BK"]["epoch_rules_json"]["default"]["ozon_category_id"] == 200001485
    pair = "200001483:971445087"
    rules = categories["BK"]["epoch_rules_json"]["field_rules_by_pair"]
    assert list(rules) == [pair]
    assert rules[pair]["9236"]["requirement"] == "shop_required"
    assert categories["CS"]["subtype_profiles_json"]["CS_blank_audio"]["ozon_type_id"] == 970892542
    attributes = client.get(f"{URL}/attributes/200001483/971445087").json()
    assert {row["attribute_id"] for row in attributes if row["is_required"]} == {
        8229, 85, 23273, 4180, 4182, 22232, 4184,
    }
    books = categories["BK"]
    books.pop("category_code")
    rules[pair]["9236"]["autofill"] = "manual"
    rules[pair]["pages"] = {"required_at_intake": False}
    assert client.put(f"{URL}/categories/BK", json=books).is_success
    books["epoch_rules_json"].pop("field_rules_by_pair")
    assert client.put(f"{URL}/categories/BK", json=books).is_success
    saved = next(row for row in client.get(f"{URL}/categories").json() if row["category_code"] == "BK")
    assert saved["epoch_rules_json"]["field_rules_by_pair"] == rules

    employee = client.post("/api/users", json={"name": "Сотрудник настроек"}).json()
    assert login(client, settings.app_pin, employee["id"]).is_success
    assert client.get(f"{URL}/accounts").is_success
    assert client.post(f"{URL}/accounts", json={"name": "Новый", "code": "MN", "credential_slot": "main"}).status_code == 403
    assert client.put(f"{URL}/categories/BK", json={}).status_code == 403


def test_persist_settings_and_reject_invalid_values(client: TestClient, settings: Settings) -> None:
    assert login(client, settings.app_pin).is_success
    accounts = f"{URL}/accounts"
    account = {"name": "Основной", "code": "мн", "credential_slot": "main", "color_hex": "#335599"}
    assert client.post(accounts, json={**account, "api_key": "must-not-echo"}).status_code == 422
    invalid = client.post(accounts, json={**account, "credential_slot": "must-not-echo"})
    assert invalid.status_code == 422
    assert "must-not-echo" not in invalid.text
    assert client.post(accounts, json=account, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    created = client.post(accounts, json=account)
    assert created.status_code == 201
    assert created.json()["code"] == "МН"
    assert created.json()["old_price_markup_pct"] == 20
    assert client.post(accounts, json={**account, "code": "OP"}).status_code == 409
    account_url = f"{accounts}/{created.json()['id']}"
    settings_update = {
        "name": "Основной", "color_hex": "#148861", "vat_rate": "0.00",
        "profile_overrides_json": {"CS": {"sku_code": "мк", "annotation_use_br": True}},
    }
    assert client.put(account_url, json=settings_update).status_code == 200
    updated = client.get(accounts).json()[-1]
    assert updated["vat_rate"] == "0"
    assert updated["profile_overrides_json"]["CS"]["sku_code"] == "МК"

    profiles = f"{URL}/categories"
    books = next(row for row in client.get(profiles).json() if row["category_code"] == "BK")
    books.pop("category_code")
    books.update(
        sku_code="кн", price_presets_json=[104, 204], defect_chips_json=["Пятно"],
        field_rules_json={"85": {"requirement": "shop_required", "hide_constant": True}},
        size_presets_json=[{"name": "A5", "length_mm": 210, "width_mm": 148, "height_mm": 10}],
        annotation_use_br=True,
    )
    assert client.put(f"{profiles}/BK", json={**books, "sku_code": "MG"}).status_code == 409
    assert client.put(f"{profiles}/BK", json={**books, "price_min": 200, "price_max": 50}).status_code == 422
    assert client.put(f"{profiles}/BK", json=books).status_code == 200
    saved = next(row for row in client.get(profiles).json() if row["category_code"] == "BK")
    assert saved["sku_code"] == "КН"
    assert saved["price_presets_json"] == [104, 204]
    assert saved["defect_chips_json"] == ["Пятно"]
    assert saved["field_rules_json"]["85"]["hide_constant"] is True
    assert saved["annotation_use_br"] is True


def test_pool_reserves_only_after_remote_check(client: TestClient, settings: Settings) -> None:
    admin = login(client, settings.app_pin).json()
    account_id = client.get(f"{URL}/accounts").json()[0]["id"]
    employee = client.post("/api/users", json={"name": "Сотрудник пула"}).json()
    assert login(client, settings.app_pin, employee["id"]).is_success
    path = f"{URL}/accounts/{account_id}/pools/BK"
    assert client.get(path).json()["remaining_count"] == 0

    class Checker:
        occupied = True
        offers = []

        async def find_existing_offer_ids(self, *, account, offer_ids):
            assert account.is_test
            self.offers = offer_ids
            return [RemoteSkuMatch(offer_ids[0], is_archived=True)] if self.occupied else []

    checker = Checker()
    client.app.dependency_overrides[sku_checker] = lambda: checker
    assert client.post(path, json={"count": 10}).status_code == 409
    assert client.get(path).json()["remaining_count"] == 0
    checker.occupied = False
    initial = client.post(path, json={"count": 10}).json()
    assert initial["remainder_start_offer_id"] == "TSBK00001"
    assert checker.offers[-1] == "TSBK00010"
    extended = client.post(path, json={"count": 20}).json()
    assert extended["carried_over_count"] == 10
    assert extended["remaining_count"] == 30
    assert checker.offers[-1] == "TSBK00030"
    assert client.post(path, json={"start_number": 40, "count": 1}).status_code == 409
    summary = client.get(f"{URL}/accounts/{account_id}/shift-summary")
    assert summary.is_success
    assert "TSBK00030" in summary.json()["text"]
    assert login(client, settings.app_pin, admin["id"]).is_success
    books = next(row for row in client.get(f"{URL}/categories").json() if row["category_code"] == "BK")
    books.pop("category_code")
    assert client.put(f"{URL}/categories/BK", json={**books, "sku_code": "KN"}).status_code == 409
    assert client.put(
        f"{URL}/accounts/{account_id}",
        json={"name": "TS", "profile_overrides_json": {"BK": {"sku_code": "KN"}}},
    ).status_code == 409
    assert client.get(path).json()["remainder_end_offer_id"] == "TSBK00030"


def test_settings_migration_preserves_existing_records(tmp_path: Path) -> None:
    import sqlite3

    from alembic import command

    from backend.tests.factories import make_alembic_config

    db_file = tmp_path / "existing.db"
    config = make_alembic_config(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    command.upgrade(config, "0003_seed_initial_admin")
    with sqlite3.connect(db_file) as db:
        db.execute(
            """
            INSERT INTO ozon_accounts (code, name, is_test, client_id_env, api_key_env)
            VALUES ('TS', 'Существующий кабинет', 1, 'OZON_TEST_CLIENT_ID', 'OZON_TEST_API_KEY')
            """
        )
    command.upgrade(config, "head")
    with sqlite3.connect(db_file) as db:
        assert db.execute("SELECT code, name FROM ozon_accounts").fetchall() == [
            ("TS", "Существующий кабинет"),
        ]
        seeded = db.execute("SELECT category_code FROM category_profiles ORDER BY category_code").fetchall()
        assert seeded == [("BK",), ("CD",), ("CS",), ("MG",), ("VN",)]



def test_variable_codes_and_six_digit_excel_pool(
    client: TestClient, settings: Settings,
) -> None:
    assert login(client, settings.app_pin).is_success
    accounts = f"{URL}/accounts"
    created = client.post(accounts, json={"name": "Проверка", "code": "shop", "credential_slot": "main"})
    assert created.status_code == 201
    assert created.json()["code"] == "SHOP"

    books = next(row for row in client.get(f"{URL}/categories").json() if row["category_code"] == "BK")
    books.pop("category_code")
    assert client.put(f"{URL}/categories/BK", json={**books, "sku_code": "BOOKS"}).is_success

    class Checker:
        async def find_existing_offer_ids(self, *, account, offer_ids):
            assert account.is_test
            assert offer_ids == ["TSBOOKS99999", "TSBOOKS100000", "TSBK99999", "TSBK100000"]
            return []

    client.app.dependency_overrides[sku_checker] = Checker
    test_account = next(row for row in client.get(accounts).json() if row["is_test"])
    path = f"{accounts}/{test_account['id']}/pools/BK"
    response = client.post(path, json={"start_number": 99_999, "count": 2})
    assert response.is_success
    assert response.json()["remainder_end_offer_id"] == "TSBOOKS100000"
    assert client.get(path).json()["remaining_count"] == 2


def test_variable_code_migration_preserves_referenced_records(tmp_path: Path) -> None:
    import sqlite3

    from alembic import command

    from backend.tests.factories import make_alembic_config

    db_file = tmp_path / "existing_skus.db"
    config = make_alembic_config(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    command.upgrade(config, "0004_seed_ozon_settings")
    with sqlite3.connect(db_file) as db:
        account_id = db.execute("SELECT id FROM ozon_accounts WHERE code = 'TS'").fetchone()[0]
        db.execute(
            "INSERT INTO sku_counters (account_id, category_code, last_number, pool_start, pool_end) "
            "VALUES (?, 'BK', 99, 90, 110)", (account_id,),
        )
        db.execute(
            "INSERT INTO sku_allocations (account_id, category_code, offer_id, number, allocation_reason) "
            "VALUES (?, 'BK', 'TSBK00099', 99, 'new')", (account_id,),
        )
    command.upgrade(config, "head")
    with sqlite3.connect(db_file) as db:
        assert db.execute("SELECT last_number, pool_end FROM sku_counters").fetchone() == (99, 110)
        assert db.execute("SELECT offer_id, number FROM sku_allocations").fetchone() == ("TSBK00099", 99)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_saved_shop_rules_are_applied_to_item_fields(client: TestClient, settings: Settings) -> None:
    from backend.services.item_patch import patch_item
    from backend.tests.factories import create_item_with_listing

    assert login(client, settings.app_pin).is_success
    account_id = client.get(f"{URL}/accounts").json()[0]["id"]
    books = next(row for row in client.get(f"{URL}/categories").json() if row["category_code"] == "BK")
    books.pop("category_code")
    books["field_rules_json"] = {
        "8857": {"requirement": "shop_required"},
        "year": {"level": "shop_recommended"},
    }

    first_save = client.put(f"{URL}/categories/BK", json=books)
    assert first_save.is_success
    assert first_save.json()["field_rules_json"]["year"]["requirement"] == "shop_recommended"
    assert "level" not in first_save.json()["field_rules_json"]["year"]

    async def create_and_check_empty_fields():
        async with client.app.state.session_factory() as session:
            item = await create_item_with_listing(session, account_id=account_id)
            result = await patch_item(
                session,
                item.id,
                base_version=item.version,
                dirty_fields={"extra_attributes_json.8857": None, "year": None},
            )
            meta = result.item.field_meta_json
            assert meta["extra_attributes_json.8857"]["status"] == "red"
            assert meta["extra_attributes_json.8857"]["soft_warnings"][0]["code"] == "shop_required_empty"
            assert meta["year"]["status"] == "yellow"
            assert meta["year"]["soft_warnings"][0]["code"] == "shop_recommended_empty"
            return item.id, result.version

    assert client.portal is not None
    item_id, version = client.portal.call(create_and_check_empty_fields)
    body = {
        "name": "Тестовый кабинет",
        "profile_overrides_json": {
            "BK": {"field_rules_json": {"extra_attributes_json.8857": {"requirement": "optional"}}},
        },
    }
    assert client.put(f"{URL}/accounts/{account_id}", json=body).is_success

    async def check_account_override():
        async with client.app.state.session_factory() as session:
            result = await patch_item(
                session,
                item_id,
                base_version=version,
                dirty_fields={"extra_attributes_json.8857": None, "year": 1970},
            )
            meta = result.item.field_meta_json
            assert meta["extra_attributes_json.8857"]["status"] == "green"
            assert "soft_warnings" not in meta["extra_attributes_json.8857"]
            assert meta["year"]["status"] == "green"
            assert "soft_warnings" not in meta["year"]

    client.portal.call(check_account_override)


def test_required_at_intake_can_change_independently_of_export_rules(client: TestClient, settings: Settings) -> None:
    assert login(client, settings.app_pin).is_success
    categories_url = f"{URL}/categories"

    def profile(code):
        response = client.get(categories_url)
        assert response.is_success, response.text
        return next(row for row in response.json() if row["category_code"] == code)

    books = profile("BK")
    magazine_rules = profile("MG")["field_rules_json"]
    physical = {"length_mm", "width_mm", "height_mm", "weight_g", "price"}
    printed = physical | {"pages", "9356", "10755"}
    for rules in (books["field_rules_json"], magazine_rules):
        assert {field for field, rule in rules.items() if rule["required_at_intake"]} == printed
    vinyl_rules = profile("VN")["field_rules_json"]
    assert {field for field, rule in vinyl_rules.items() if rule["required_at_intake"]} == physical
    books.pop("category_code")
    books["field_rules_json"].update(
        price={"required_at_intake": True},
        pages={"requirement": "shop_required"},
    )
    saved = client.put(f"{categories_url}/BK", json=books)
    assert saved.is_success, saved.text
    rules = profile("BK")["field_rules_json"]
    assert rules["price"]["required_at_intake"] is True
    assert rules["price"]["requirement"] == "optional"
    assert rules["pages"]["required_at_intake"] is False
    assert rules["pages"]["requirement"] == "shop_required"
    assert profile("MG")["field_rules_json"] == magazine_rules

    books["field_rules_json"]["price"]["required_at_intake"] = False
    books["field_rules_json"]["pages"]["required_at_intake"] = True
    updated = client.put(f"{categories_url}/BK", json=books)
    assert updated.is_success, updated.text
    changed = profile("BK")["field_rules_json"]
    assert changed["price"]["required_at_intake"] is False
    assert changed["price"]["requirement"] == "optional"
    assert changed["pages"]["required_at_intake"] is True
    assert changed["pages"]["requirement"] == "shop_required"


def test_account_export_only_rule_retains_inherited_intake_requirement(client: TestClient, settings: Settings) -> None:
    assert login(client, settings.app_pin).is_success
    accounts_url = f"{URL}/accounts"
    account, = client.get(accounts_url).json()
    books = next(row for row in client.get(f"{URL}/categories").json() if row["category_code"] == "BK")
    assert books["field_rules_json"]["pages"]["required_at_intake"] is True

    def save_rule(rule):
        response = client.put(f"{accounts_url}/{account['id']}", json={
            "name": account["name"],
            "profile_overrides_json": {"BK": {"field_rules_json": {"pages": rule}}},
        })
        assert response.is_success, response.text
        saved, = client.get(accounts_url).json()
        return saved["profile_overrides_json"]["BK"]["field_rules_json"]["pages"]

    override = save_rule({"requirement": "shop_recommended"})
    assert override == {"requirement": "shop_recommended"}
    assert save_rule({"level": "optional", "required_at_intake": False}) == {
        "requirement": "optional", "required_at_intake": False,
    }



def test_format_change_during_remote_pool_verification_requires_new_check(client, settings):
    assert login(client, settings.app_pin).is_success
    account, = client.get(f"{URL}/accounts").json()
    path = f"{URL}/accounts/{account['id']}"
    pool = f"{path}/pools/CS"
    old_options = {"sku_codes": {"CS": "MC"}, "CS": {"annotation_use_br": True}}
    assert client.put(path, json={"name": account["name"], "profile_overrides_json": old_options}).is_success
    saved, = client.get(f"{URL}/accounts").json()
    assert saved["profile_overrides_json"] == {"CS": {"sku_code": "MC", "annotation_use_br": True}}
    mixed = {"sku_code": "MC", "annotation_use_br": True, "sku_shop_separator": "-", "sku_number_separator": "_"}
    body = {"name": account["name"], "profile_overrides_json": {"CS": mixed}}

    class Checker:
        async def find_existing_offer_ids(self, *, account, offer_ids):
            assert offer_ids[:2] == ["TSMC0042", "TSMC0043"]
            assert {"TSMC00042", "TSMC00043", "TSCS0042", "TSCS00042", "TSCS0043", "TSCS00043"} <= set(offer_ids)
            response = await asyncio.to_thread(client.put, path, json=body)
            assert response.is_success
            return []

    client.app.dependency_overrides[sku_checker] = Checker
    assert client.post(pool, json={"start_number": 42, "count": 2}).status_code == 422
    assert client.get(pool).json()["remaining_count"] == 0

    class RetryChecker:
        async def find_existing_offer_ids(self, *, account, offer_ids):
            assert offer_ids[:2] == ["TS-MC_0042", "TS-MC_0043"]
            assert {"TS-MC_00042", "TS-MC_00043", "TSMC0042", "TSMC00042", "TSCS00042"} <= set(offer_ids)
            return []

    client.app.dependency_overrides[sku_checker] = RetryChecker
    assert client.post(pool, json={"start_number": 42, "count": 2}).is_success
    for field, value in [("sku_shop_separator", ""), ("sku_number_separator", "-"), ("sku_code", "CC")]:
        changed = {**body, "profile_overrides_json": {"CS": {**mixed, field: value}}}
        rejected = client.put(path, json=changed)
        assert rejected.status_code == 409
        detail = rejected.json()["detail"]
        assert detail["code"] == "sku_pool_active"
        assert detail["category_codes"] == ["CS"]
        assert "действующий пул Excel" in detail["message"]
    assert client.put(path, json=body).is_success
    assert client.get(pool).json()["remainder_end_offer_id"] == "TS-MC_0043"
    saved, = client.get(f"{URL}/accounts").json()
    assert saved["profile_overrides_json"] == {"CS": mixed}


def test_account_save_reports_only_changed_formats_blocked_by_excel_pools(client, settings):
    assert login(client, settings.app_pin).is_success
    accounts_url = f"{URL}/accounts"
    account, = client.get(accounts_url).json()
    assert account["code"] == "TS"
    path = f"{accounts_url}/{account['id']}"

    class Checker:
        async def find_existing_offer_ids(self, *, account, offer_ids):
            return []

    client.app.dependency_overrides[sku_checker] = Checker
    for code in ("CS", "MG", "VN"):
        assert client.post(f"{path}/pools/{code}", json={"start_number": 42, "count": 3}).is_success

    rejected = client.put(path, json={
        "name": "Несохранённое название",
        "profile_overrides_json": {
            "CS": {"sku_code": "MC"},
            "MG": {"sku_number_separator": "_"},
            "BK": {"sku_shop_separator": "-"},
        },
    })
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["category_codes"] == ["CS", "MG"]
    assert client.get(accounts_url).json() == [account]
    cassette_pool = client.get(f"{path}/pools/CS").json()
    assert cassette_pool["remaining_count"] == 3
    assert cassette_pool["remainder_end_offer_id"] == "TSCS0044"


def test_format_validation_checks_duplicate_codes_and_separator_length(client, settings):
    assert login(client, settings.app_pin).is_success
    account, = client.get(f"{URL}/accounts").json()
    path = f"{URL}/accounts/{account['id']}"

    def save(**override):
        return client.put(path, json={"name": account["name"], "profile_overrides_json": {"CS": override}})

    assert save(sku_shop_separator="/").status_code == 422
    assert save(sku_number_separator=None).status_code == 422
    assert save(sku_shop_separator="-", sku_code="BK").status_code == 409
    assert save(sku_shop_separator="-", sku_number_separator="_", sku_code="C" * 37).status_code == 422
    assert save(sku_shop_separator="-", sku_number_separator="_", sku_code="C" * 36).is_success


def test_category_annotation_defect_warning_api_permissions_and_compatibility(client: TestClient, settings: Settings) -> None:
    assert login(client, settings.app_pin).is_success
    categories = client.get(f"{URL}/categories").json()
    books = next(row for row in categories if row["category_code"] == "BK")
    assert books["annotation_defect_warning"] == ""

    warning = "ВНИМАНИЕ! КНИГА НЕ НОВАЯ. Имеются повреждения, см. доп. фото."
    template = "{defect_warning}\n\n{annotation_plot}\n\nУпакуем бережно."
    payload = {k: v for k, v in books.items() if k != "category_code"}
    payload["annotation_template"] = template
    payload["annotation_defect_warning"] = warning

    updated = client.put(f"{URL}/categories/BK", json=payload)
    assert updated.status_code == 200, updated.text
    assert updated.json()["annotation_defect_warning"] == warning
    assert updated.json()["annotation_template"] == template

    # Older client omitting annotation_defect_warning preserves saved value
    legacy_payload = {k: v for k, v in payload.items() if k != "annotation_defect_warning"}
    legacy_save = client.put(f"{URL}/categories/BK", json=legacy_payload)
    assert legacy_save.status_code == 200, legacy_save.text
    assert legacy_save.json()["annotation_defect_warning"] == warning

    # Explicit empty string clears the warning
    cleared = client.put(f"{URL}/categories/BK", json={**payload, "annotation_defect_warning": ""})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["annotation_defect_warning"] == ""

    # Restore value and verify employee can read it but cannot modify the profile
    assert client.put(f"{URL}/categories/BK", json=payload).status_code == 200
    employee = client.post("/api/users", json={"name": "Сотрудник шаблонов"}).json()
    assert login(client, settings.app_pin, employee["id"]).is_success
    readable = next(row for row in client.get(f"{URL}/categories").json() if row["category_code"] == "BK")
    assert readable["annotation_defect_warning"] == warning
    assert client.put(f"{URL}/categories/BK", json={**payload, "annotation_defect_warning": "Другое"}).status_code == 403


def test_category_sku_min_digits_shared_multi_cabinet_pool_blockers_and_concurrency(
    client: TestClient, settings: Settings,
) -> None:
    from backend.services.sku import allocate_next_sku

    assert login(client, settings.app_pin).is_success
    categories = {row["category_code"]: row for row in client.get(f"{URL}/categories").json()}
    assert categories["BK"]["sku_min_digits"] == 5
    for code in ("MG", "VN", "CS", "CD"):
        assert categories[code]["sku_min_digits"] == 4

    # Create a second cabinet (`MN`) while keeping `TS` test cabinet.
    ts_account, = client.get(f"{URL}/accounts").json()
    created_mn = client.post(
        f"{URL}/accounts",
        json={"name": "Основной магазин", "code": "MN", "credential_slot": "main"},
    )
    assert created_mn.status_code == 201, created_mn.text
    mn_account = created_mn.json()

    # Account profile overrides cannot override shared `sku_min_digits`.
    forbidden_override = client.put(
        f"{URL}/accounts/{ts_account['id']}",
        json={"name": ts_account["name"], "profile_overrides_json": {"CS": {"sku_min_digits": 6}}},
    )
    assert forbidden_override.status_code == 422
    assert "общем профиле категории" in forbidden_override.json()["detail"]

    # Configure distinct prefix/separators on TS (`TS-MC_`) while MN keeps default (`MNCS`).
    assert client.put(
        f"{URL}/accounts/{ts_account['id']}",
        json={
            "name": ts_account["name"],
            "profile_overrides_json": {
                "CS": {"sku_code": "MC", "sku_shop_separator": "-", "sku_number_separator": "_"},
            },
        },
    ).is_success

    class EmptyChecker:
        async def find_existing_offer_ids(self, *, account, offer_ids):
            return []

    client.app.dependency_overrides[sku_checker] = EmptyChecker

    # Reserve pool in SECOND cabinet (`MN`) for CS: shared 4-digit width, independent counter.
    mn_pool = client.post(f"{URL}/accounts/{mn_account['id']}/pools/CS", json={"start_number": 42, "count": 1})
    assert mn_pool.is_success, mn_pool.text
    assert mn_pool.json()["min_digits"] == 4
    assert mn_pool.json()["remainder_start_offer_id"] == "MNCS0042"

    # Blockers endpoint reports MN as blocking CS.
    blockers = client.get(f"{URL}/categories/sku-pool-blockers").json()
    assert blockers["CS"] == [{
        "account_id": mn_account["id"],
        "account_code": "MN",
        "account_name": "Основной магазин",
        "remaining_count": 1,
    }]

    # Attempting to change CS `sku_min_digits` is blocked with 409 naming MN.
    cs_payload = {k: v for k, v in categories["CS"].items() if k != "category_code"}
    blocked = client.put(f"{URL}/categories/CS", json={**cs_payload, "sku_min_digits": 6})
    assert blocked.status_code == 409
    assert "Основной магазин" in blocked.json()["detail"]
    assert "MN" in blocked.json()["detail"]
    assert "остаток 1 шт." in blocked.json()["detail"]

    # Saving unrelated category fields (and omitting `sku_min_digits`) still succeeds while pool exists.
    unrelated = {k: v for k, v in cs_payload.items() if k != "sku_min_digits"}
    unrelated["display_name"] = "Кассеты и плёнки"
    saved_unrelated = client.put(f"{URL}/categories/CS", json=unrelated)
    assert saved_unrelated.is_success, saved_unrelated.text
    assert saved_unrelated.json()["sku_min_digits"] == 4

    # Reserve a pool in TS too and verify BOTH cabinets appear in blockers and 409 message.
    ts_pool = client.post(f"{URL}/accounts/{ts_account['id']}/pools/CS", json={"start_number": 42, "count": 1})
    assert ts_pool.is_success, ts_pool.text
    assert ts_pool.json()["remainder_start_offer_id"] == "TS-MC_0042"
    both_blocked = client.put(f"{URL}/categories/CS", json={**cs_payload, "sku_min_digits": 6})
    assert both_blocked.status_code == 409
    assert "TS" in both_blocked.json()["detail"]
    assert "MN" in both_blocked.json()["detail"]

    # Spend pools in both cabinets (`TS-MC_0042` and `MNCS0042`) — independent counters, shared width.
    async def spend_both():
        async with client.app.state.session_factory() as session:
            r_ts = await allocate_next_sku(session, account_id=ts_account["id"], category_code="CS")
            r_mn = await allocate_next_sku(session, account_id=mn_account["id"], category_code="CS")
            return r_ts.offer_id, r_mn.offer_id

    assert client.portal is not None
    assert client.portal.call(spend_both) == ("TS-MC_0042", "MNCS0042")
    assert "CS" not in client.get(f"{URL}/categories/sku-pool-blockers").json()

    # Concurrent `sku_min_digits` change during remote Ozon verification rejects stale pool reservation.
    class RacingChecker:
        async def find_existing_offer_ids(self, *, account, offer_ids):
            assert offer_ids[0] == "TS-MC_0043"
            changed = await asyncio.to_thread(
                client.put,
                f"{URL}/categories/CS",
                json={**cs_payload, "sku_min_digits": 6},
            )
            assert changed.is_success, changed.text
            return []

    client.app.dependency_overrides[sku_checker] = RacingChecker
    stale_pool = client.post(f"{URL}/accounts/{ts_account['id']}/pools/CS", json={"start_number": 43, "count": 1})
    assert stale_pool.status_code == 422
    assert client.get(f"{URL}/accounts/{ts_account['id']}/pools/CS").json()["remaining_count"] == 0

    # Retrying with fresh format succeeds with 6 digits in both cabinets.
    client.app.dependency_overrides[sku_checker] = EmptyChecker
    fresh_ts = client.post(f"{URL}/accounts/{ts_account['id']}/pools/CS", json={"start_number": 43, "count": 1})
    assert fresh_ts.is_success, fresh_ts.text
    assert fresh_ts.json()["remainder_start_offer_id"] == "TS-MC_000043"
    fresh_mn = client.post(f"{URL}/accounts/{mn_account['id']}/pools/CS", json={"start_number": 43, "count": 1})
    assert fresh_mn.is_success, fresh_mn.text
    assert fresh_mn.json()["remainder_start_offer_id"] == "MNCS000043"

    # Validation bounds (0 and 11 rejected) and employee permission check.
    assert client.put(f"{URL}/categories/BK", json={**{k: v for k, v in categories["BK"].items() if k != "category_code"}, "sku_min_digits": 0}).status_code == 422
    assert client.put(f"{URL}/categories/BK", json={**{k: v for k, v in categories["BK"].items() if k != "category_code"}, "sku_min_digits": 11}).status_code == 422

    employee = client.post("/api/users", json={"name": "Сотрудник артикулов"}).json()
    assert login(client, settings.app_pin, employee["id"]).is_success
    assert client.get(f"{URL}/categories/sku-pool-blockers").is_success
    assert client.put(f"{URL}/categories/BK", json={**{k: v for k, v in categories["BK"].items() if k != "category_code"}, "sku_min_digits": 4}).status_code == 403


def test_account_save_preserves_overrides_legacy_formats_and_disabled_categories(client, settings):
    assert login(client, settings.app_pin).is_success
    accounts_url = f"{URL}/accounts"
    ts_account, = client.get(accounts_url).json()
    assert ts_account["profile_overrides_json"] is None

    # Second cabinet created cleanly without overrides.
    mn_created = client.post(accounts_url, json={
        "name": "Второй кабинет",
        "code": "MN",
        "credential_slot": "main",
    })
    assert mn_created.is_success, mn_created.text
    mn_account = mn_created.json()
    assert mn_account["profile_overrides_json"] is None

    # Shared category profile snapshot for later immutability check.
    bk_before = next(c for c in client.get(f"{URL}/categories").json() if c["category_code"] == "BK")

    # Seed legacy SKU storage formats plus non-SKU overrides directly in TS.
    legacy_payload = {
        "sku_codes": {"CS": "MC"},
        "VN": "VL",
        "CS": {
            "sku_shop_separator": "-",
            "sku_number_separator": "_",
            "annotation_use_br": True,
            "price_min": 500,
            "field_rules_json": {"pages": {"requirement": "shop_required"}},
            "sku_previous_prefixes": ["TSOLD"],
        },
        "BK": {"price_min": 104},
    }

    async def seed_legacy():
        async with client.app.state.session_factory() as session:
            row = await session.get(OzonAccount, ts_account["id"])
            assert row is not None
            row.profile_overrides_json = legacy_payload
            await session.commit()

    assert client.portal is not None
    client.portal.call(seed_legacy)

    # GET normalizes legacy formats and hides internal sku_previous_prefixes from API payload.
    ts_loaded = next(a for a in client.get(accounts_url).json() if a["id"] == ts_account["id"])
    assert ts_loaded["profile_overrides_json"] == {
        "CS": {
            "sku_code": "MC",
            "sku_shop_separator": "-",
            "sku_number_separator": "_",
            "annotation_use_br": True,
            "price_min": 500,
            "field_rules_json": {"pages": {"requirement": "shop_required"}},
        },
        "VN": {"sku_code": "VL"},
        "BK": {"price_min": 104},
    }

    # Disable VN, rename TS and change VAT while keeping its overrides (including disabled VN).
    assert client.patch(f"{URL}/categories/VN/status", json={"is_active": False}).is_success
    saved = client.put(f"{accounts_url}/{ts_account['id']}", json={
        "name": "TS обновлённый",
        "vat_rate": "0.22",
        "profile_overrides_json": ts_loaded["profile_overrides_json"],
    })
    assert saved.is_success, saved.text
    assert saved.json()["name"] == "TS обновлённый"
    assert saved.json()["vat_rate"] == "0.22"
    assert saved.json()["profile_overrides_json"] == ts_loaded["profile_overrides_json"]

    # Return CS to common prefix (omit sku_code) while keeping both separators and non-SKU rules.
    cs_without_local_prefix = {
        key: value for key, value in ts_loaded["profile_overrides_json"]["CS"].items() if key != "sku_code"
    }
    after_reset_payload = {
        **ts_loaded["profile_overrides_json"],
        "CS": cs_without_local_prefix,
    }
    reset = client.put(f"{accounts_url}/{ts_account['id']}", json={
        "name": "TS обновлённый",
        "vat_rate": "0.22",
        "profile_overrides_json": after_reset_payload,
    })
    assert reset.is_success, reset.text
    assert reset.json()["profile_overrides_json"] == after_reset_payload

    # Re-enable VN and verify raw DB keeps both old history and newly added TS-MC_ prefix.
    assert client.patch(f"{URL}/categories/VN/status", json={"is_active": True}).is_success

    async def read_raw_overrides():
        async with client.app.state.session_factory() as session:
            row = await session.get(OzonAccount, ts_account["id"])
            assert row is not None
            return row.profile_overrides_json

    raw = client.portal.call(read_raw_overrides)
    assert raw["CS"]["sku_previous_prefixes"] == ["TSOLD", "TS-MC_"]
    assert raw["CS"]["sku_shop_separator"] == "-"
    assert raw["CS"]["sku_number_separator"] == "_"
    assert raw["CS"]["annotation_use_br"] is True
    assert raw["CS"]["price_min"] == 500
    assert raw["CS"]["field_rules_json"] == {"pages": {"requirement": "shop_required"}}
    assert raw["VN"] == {"sku_code": "VL"}
    assert raw["BK"] == {"price_min": 104}

    # Verify the other cabinet and shared category profile were not modified.
    mn_after = next(a for a in client.get(accounts_url).json() if a["id"] == mn_account["id"])
    assert mn_after == mn_account
    bk_after = next(c for c in client.get(f"{URL}/categories").json() if c["category_code"] == "BK")
    assert bk_after == bk_before
