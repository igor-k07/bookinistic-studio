"""Category profile lifecycle: create, duplicate, enable/disable, unbound drafts, and migration 0014."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.api.settings import sku_checker
from backend.config import Settings
from backend.db.models import Base, CategoryProfile, OzonAccount, SkuAllocation, SkuCounter, SkuHistory
from backend.services.sku.types import RemoteSkuMatch
from backend.tests.test_auth import client, login, settings

URL = "/api/settings"


class _CleanRemoteChecker:
    async def find_existing_offer_ids(
        self,
        *,
        account: OzonAccount,
        offer_ids: list[str],
    ) -> list[RemoteSkuMatch]:
        return []


def _base_category_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "category_code": "POSTER",
        "display_name": "Плакаты",
        "sku_code": "PL",
        "sku_min_digits": 4,
        "ozon_category_id": None,
        "ozon_type_id": None,
        "packaging_mm": 12,
        "packaging_g": 45,
        "price_presets_json": [354, 754],
        "price_min": 100,
        "price_max": 5000,
        "price_must_end_with": "4",
        "defect_chips_json": ["Надрыв края", "Потёртость"],
        "annotation_template": "{annotation_plot}\n\n{defect_warning}",
        "annotation_defect_warning": "ВНИМАНИЕ! Имеются следы времени.",
        "field_rules_json": {
            "price": {"requirement": "optional", "autofill": "auto", "hide_constant": False, "required_at_intake": True},
            "length_mm": {"requirement": "optional", "autofill": "auto", "hide_constant": False, "required_at_intake": True},
        },
        "max_photos_single": 6,
        "max_photos_bundle": 12,
    }
    payload.update(overrides)
    return payload


def test_manager_cannot_create_duplicate_or_toggle_category(client: TestClient, settings: Settings) -> None:
    assert login(client, settings.app_pin).is_success
    employee = client.post("/api/users", json={"name": "Менеджер категорий"}).json()
    assert login(client, settings.app_pin, employee["id"]).is_success

    assert client.post(f"{URL}/categories", json=_base_category_payload()).status_code == 403
    assert client.post(
        f"{URL}/categories/BK/duplicate",
        json={"category_code": "BK2", "display_name": "Книги 2", "sku_code": "BKB"},
    ).status_code == 403
    assert client.patch(
        f"{URL}/categories/BK/status",
        json={"is_active": False},
    ).status_code == 403


def test_create_category_from_scratch_validation_and_multi_account_use(
    client: TestClient, settings: Settings,
) -> None:
    client.app.dependency_overrides[sku_checker] = _CleanRemoteChecker
    try:
        assert login(client, settings.app_pin).is_success
        ts_account = client.get(f"{URL}/accounts").json()[0]
        second_account = client.post(
            f"{URL}/accounts",
            json={"name": "Второй тестовый", "code": "MN", "credential_slot": "main"},
        ).json()

        # Invalid codes and half-bound Ozon target are rejected with 422
        assert client.post(f"{URL}/categories", json=_base_category_payload(category_code="sku_codes")).status_code == 422
        assert client.post(f"{URL}/categories", json=_base_category_payload(category_code="bad/code")).status_code == 422
        assert client.post(f"{URL}/categories", json=_base_category_payload(ozon_category_id=12345, ozon_type_id=None)).status_code == 422
        assert client.post(f"{URL}/categories", json=_base_category_payload(ozon_category_id=None, ozon_type_id=54321)).status_code == 422

        # Lowercase code normalizes to uppercase and persists all profile fields
        created = client.post(f"{URL}/categories", json=_base_category_payload(category_code="poster"))
        assert created.status_code == 201
        body = created.json()
        assert body["category_code"] == "POSTER"
        assert body["is_active"] is True
        assert body["ozon_category_id"] is None
        assert body["ozon_type_id"] is None
        assert body["sku_code"] == "PL"
        assert body["sku_min_digits"] == 4
        assert body["packaging_mm"] == 12
        assert body["annotation_defect_warning"] == "ВНИМАНИЕ! Имеются следы времени."

        # Duplicate code (case-insensitive) returns 409
        dup_code = client.post(f"{URL}/categories", json=_base_category_payload(category_code="poster", sku_code="PX"))
        assert dup_code.status_code == 409

        # Both accounts can reserve pools and issue SKUs independently for the new category
        for acc, expected_prefix in ((ts_account, "TSPL"), (second_account, "MNPL")):
            pool = client.post(f"{URL}/accounts/{acc['id']}/pools/POSTER", json={"count": 3, "start_number": 42})
            assert pool.status_code == 200
            assert pool.json()["prefix"] == expected_prefix
            assert pool.json()["remainder_start_offer_id"] == f"{expected_prefix}0042"
            assert pool.json()["remainder_end_offer_id"] == f"{expected_prefix}0044"

        # Unbound draft can be created, edited, and assigned a SKU, but upload is blocked with explanation
        draft_resp = client.post("/api/items", json={"account_id": ts_account["id"], "category_code": "POSTER"})
        assert draft_resp.status_code == 201
        draft = draft_resp.json()
        patched = client.patch(
            f"/api/items/{draft['id']}",
            json={"base_version": draft["version"], "dirty_fields": {"base_title": "Плакат 1968", "price": 504}},
        )
        assert patched.status_code == 200
        assigned = client.post(f"/api/items/{draft['id']}/assign-sku?account_id={ts_account['id']}")
        assert assigned.status_code == 200
        assert assigned.json()["listings"][0]["offer_id"] == "TSPL0042"

        upload_resp = client.post(
            "/api/uploads",
            json={"account_id": ts_account["id"], "item_ids": [draft["id"]], "action": "upload"},
        )
        assert upload_resp.status_code == 409
        assert "не привязана к Ozon" in upload_resp.json()["detail"]

        batch_resp = client.post(
            "/api/uploads",
            json={"account_id": ts_account["id"], "item_ids": [draft["id"]], "action": "batch"},
        )
        assert batch_resp.status_code == 409
        assert "не привязана к Ozon" in batch_resp.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_prefix_conflict_with_override_in_another_account(client: TestClient, settings: Settings) -> None:
    assert login(client, settings.app_pin).is_success
    second_account = client.post(
        f"{URL}/accounts",
        json={"name": "Второй кабинет", "code": "MN", "credential_slot": "main"},
    ).json()

    # Override CS prefix to MC only in the second account
    update_body = {
        k: second_account[k]
        for k in (
            "name", "color_hex", "vat_rate", "auto_action_enabled", "auto_generate_barcode",
            "old_price_enabled", "price_warning_pct", "old_price_markup_pct",
            "old_price_low_threshold_rub", "old_price_min_diff_rub", "old_price_min_discount_pct",
            "old_price_high_threshold_rub", "old_price_high_min_diff_rub",
        )
    }
    update_body["profile_overrides_json"] = {"CS": {"sku_code": "MC"}}
    assert client.put(f"{URL}/accounts/{second_account['id']}", json=update_body).status_code == 200

    # Creating or duplicating a new category with sku_code="MC" conflicts with MN's override
    conflict_create = client.post(f"{URL}/categories", json=_base_category_payload(category_code="MINI", sku_code="MC"))
    assert conflict_create.status_code == 409
    assert "MN" in conflict_create.json()["detail"]

    conflict_dup = client.post(
        f"{URL}/categories/CS/duplicate",
        json={"category_code": "CS2", "display_name": "Кассеты 2", "sku_code": "MC"},
    )
    assert conflict_dup.status_code == 409
    assert "MN" in conflict_dup.json()["detail"]


def test_duplicate_category_is_independent_and_drops_counters_pools_and_history(
    client: TestClient, settings: Settings,
) -> None:
    client.app.dependency_overrides[sku_checker] = _CleanRemoteChecker
    try:
        assert login(client, settings.app_pin).is_success
        ts_account = client.get(f"{URL}/accounts").json()[0]

        # Seed CS with pool, allocation, history, and account override
        assert client.post(f"{URL}/accounts/{ts_account['id']}/pools/CS", json={"count": 5, "start_number": 42}).status_code == 200
        draft = client.post("/api/items", json={"account_id": ts_account["id"], "category_code": "CS"}).json()
        assert client.post(f"/api/items/{draft['id']}/assign-sku?account_id={ts_account['id']}").status_code == 200

        async def _seed_history_and_prev_digits() -> None:
            async with client.app.state.session_factory() as session:
                cs = await session.get(CategoryProfile, "CS")
                assert cs is not None
                cs.sku_previous_min_digits_json = [5]
                session.add(
                    SkuHistory(
                        item_id=draft["id"],
                        account_id=ts_account["id"],
                        old_offer_id="OLD-CS-1",
                        new_offer_id="TSCS0042",
                    )
                )
                await session.commit()

        asyncio.run(_seed_history_and_prev_digits())

        # Duplicate CS into CS_COPY
        dup = client.post(
            f"{URL}/categories/CS/duplicate",
            json={"category_code": "CS_COPY", "display_name": "Кассеты хром", "sku_code": "CH"},
        )
        assert dup.status_code == 201
        copied = dup.json()
        original = next(row for row in client.get(f"{URL}/categories").json() if row["category_code"] == "CS")
        assert copied["category_code"] == "CS_COPY"
        assert copied["display_name"] == "Кассеты хром"
        assert copied["sku_code"] == "CH"
        assert copied["sku_min_digits"] == original["sku_min_digits"]
        assert copied["ozon_category_id"] == original["ozon_category_id"]
        assert copied["ozon_type_id"] == original["ozon_type_id"]
        assert copied["field_rules_json"] == original["field_rules_json"]
        assert copied["subtype_profiles_json"] == original["subtype_profiles_json"]
        assert copied["is_active"] is True

        # Verify no counters, allocations, history, or previous min digits were copied
        async def _check_isolation() -> None:
            async with client.app.state.session_factory() as session:
                clone_row = await session.get(CategoryProfile, "CS_COPY")
                assert clone_row is not None
                assert clone_row.sku_previous_min_digits_json is None
                counter = await session.get(SkuCounter, (ts_account["id"], "CS_COPY"))
                assert counter is None
                allocs = list(await session.scalars(select(SkuAllocation).where(SkuAllocation.category_code == "CS_COPY")))
                assert allocs == []

        asyncio.run(_check_isolation())

        # Pool for the copy starts clean (unconfigured, last_number=0)
        copy_pool = client.get(f"{URL}/accounts/{ts_account['id']}/pools/CS_COPY").json()
        assert copy_pool["last_number"] == 0
        assert copy_pool["remaining_count"] == 0

        # Editing the copy does not affect the original
        edit_copy = dict(copied)
        edit_copy.pop("category_code")
        edit_copy["annotation_template"] = "Только для хром-кассет"
        edit_copy["packaging_mm"] = 25
        assert client.put(f"{URL}/categories/CS_COPY", json=edit_copy).status_code == 200

        refreshed_cs = next(row for row in client.get(f"{URL}/categories").json() if row["category_code"] == "CS")
        assert refreshed_cs["annotation_template"] == original["annotation_template"]
        assert refreshed_cs["packaging_mm"] == original["packaging_mm"]
    finally:
        client.app.dependency_overrides.clear()


def test_disable_and_reenable_category_preserves_drafts_history_and_pool(
    client: TestClient, settings: Settings,
) -> None:
    client.app.dependency_overrides[sku_checker] = _CleanRemoteChecker
    try:
        assert login(client, settings.app_pin).is_success
        ts_account = client.get(f"{URL}/accounts").json()[0]

        # Reserve pool, create draft, assign SKU
        assert client.post(f"{URL}/accounts/{ts_account['id']}/pools/VN", json={"count": 3, "start_number": 10}).status_code == 200
        vn_draft = client.post("/api/items", json={"account_id": ts_account["id"], "category_code": "VN"}).json()
        assert client.post(f"/api/items/{vn_draft['id']}/assign-sku?account_id={ts_account['id']}").status_code == 200
        bk_draft = client.post("/api/items", json={"account_id": ts_account["id"], "category_code": "BK"}).json()

        # Disable VN despite existing draft, allocation, and active pool
        disabled = client.patch(f"{URL}/categories/VN/status", json={"is_active": False})
        assert disabled.status_code == 200
        assert disabled.json()["is_active"] is False

        # Creating a new item or switching another draft to VN is blocked (422)
        assert client.post("/api/items", json={"account_id": ts_account["id"], "category_code": "VN"}).status_code == 422
        switch_resp = client.patch(
            f"/api/items/{bk_draft['id']}",
            json={"base_version": bk_draft["version"], "dirty_fields": {"category_code": "VN"}},
        )
        assert switch_resp.status_code == 422

        # Existing draft in VN remains readable and editable
        fetched = client.get(f"/api/items/{vn_draft['id']}")
        assert fetched.status_code == 200
        edited = client.patch(
            f"/api/items/{vn_draft['id']}",
            json={"base_version": fetched.json()["version"], "dirty_fields": {"base_title": "Пластинка 1975", "price": 904}},
        )
        assert edited.status_code == 200
        assert edited.json()["price"] == 904

        # Re-enable VN: pool, counter, and next number are preserved
        enabled = client.patch(f"{URL}/categories/VN/status", json={"is_active": True})
        assert enabled.status_code == 200
        assert enabled.json()["is_active"] is True

        pool_after = client.get(f"{URL}/accounts/{ts_account['id']}/pools/VN").json()
        assert pool_after["last_number"] == 10
        assert pool_after["remaining_count"] == 2
        assert pool_after["remainder_start_offer_id"] == "TSVN0011"

        next_draft = client.post("/api/items", json={"account_id": ts_account["id"], "category_code": "VN"})
        assert next_draft.status_code == 201
        assigned_next = client.post(f"/api/items/{next_draft.json()['id']}/assign-sku?account_id={ts_account['id']}")
        assert assigned_next.status_code == 200
        assert assigned_next.json()["listings"][0]["offer_id"] == "TSVN0011"
    finally:
        client.app.dependency_overrides.clear()


def test_clone_item_in_disabled_category_is_rejected(
    client: TestClient, settings: Settings,
) -> None:
    assert login(client, settings.app_pin).is_success
    ts_account = client.get(f"{URL}/accounts").json()[0]

    vn_draft = client.post("/api/items", json={"account_id": ts_account["id"], "category_code": "VN"}).json()
    assert client.patch(f"{URL}/categories/VN/status", json={"is_active": False}).status_code == 200

    clone_resp = client.post(
        f"/api/items/{vn_draft['id']}/clone",
        json={"account_id": ts_account["id"]},
    )
    assert clone_resp.status_code == 422
    assert "Категория отключена" in clone_resp.json()["detail"]

    # Existing draft remains accessible and editable, and no clone was created
    items = client.get(f"/api/items?account_id={ts_account['id']}").json()
    assert [row["id"] for row in items if row["category_code"] == "VN"] == [vn_draft["id"]]
    edited = client.patch(
        f"/api/items/{vn_draft['id']}",
        json={"base_version": vn_draft["version"], "dirty_fields": {"base_title": "Пластинка"}},
    )
    assert edited.status_code == 200

    # Re-enabling the category allows cloning again
    assert client.patch(f"{URL}/categories/VN/status", json={"is_active": True}).status_code == 200
    cloned_after = client.post(
        f"/api/items/{vn_draft['id']}/clone",
        json={"account_id": ts_account["id"]},
    )
    assert cloned_after.status_code == 201
    assert cloned_after.json()["category_code"] == "VN"


def test_concurrent_category_creation_allows_only_one(client: TestClient, settings: Settings) -> None:
    assert login(client, settings.app_pin).is_success
    cookies = dict(client.cookies)

    async def _run_concurrent() -> list[int]:
        transport = ASGITransport(app=client.app)
        async with AsyncClient(transport=transport, base_url="http://testserver", cookies=cookies) as ac:
            r1, r2 = await asyncio.gather(
                ac.post(f"{URL}/categories", json=_base_category_payload(category_code="RACE", sku_code="RC")),
                ac.post(f"{URL}/categories", json=_base_category_payload(category_code="RACE", sku_code="RC")),
            )
            return sorted([r1.status_code, r2.status_code])

    statuses = asyncio.run(_run_concurrent())
    assert statuses == [201, 409]


def test_migration_0014_upgrade_and_downgrade_preserves_existing_data(tmp_path: Path) -> None:
    db_path = tmp_path / "mig0014.db"
    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    command.upgrade(cfg, "0013_sku_min_digits")

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sku_counters (account_id, category_code, last_number, pool_mode_enabled, pool_start, pool_end, updated_at) "
                    "VALUES (1, 'BK', 15, 1, 10, 20, '2026-12-21T12:00:00Z')"
                )
            )
        command.upgrade(cfg, "0014_category_management")

        with engine.connect() as conn:
            rows = conn.execute(text("SELECT category_code, is_active, ozon_category_id, ozon_type_id FROM category_profiles ORDER BY category_code")).all()
            assert len(rows) == 5
            assert all(row.is_active == 1 for row in rows)
            counter = conn.execute(text("SELECT last_number, pool_start, pool_end FROM sku_counters WHERE account_id = 1 AND category_code = 'BK'")).one()
            assert (counter.last_number, counter.pool_start, counter.pool_end) == (15, 10, 20)

        command.downgrade(cfg, "0013_sku_min_digits")
        command.upgrade(cfg, "0014_category_management")
    finally:
        engine.dispose()


@pytest.mark.parametrize("schema_source", ["orm", "migration"])
def test_ozon_binding_pair_check_constraint_rejects_partial_nulls(
    tmp_path: Path,
    schema_source: str,
) -> None:
    db_path = tmp_path / f"binding_pair_{schema_source}.db"
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        if schema_source == "orm":
            Base.metadata.create_all(engine)
        else:
            cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
            cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
            command.upgrade(cfg, "0014_category_management")

        with Session(engine) as session:
            session.add(
                CategoryProfile(
                    category_code="UNBOUND",
                    sku_code="UB",
                    display_name="Без привязки",
                    ozon_category_id=None,
                    ozon_type_id=None,
                )
            )
            session.add(
                CategoryProfile(
                    category_code="BOUND",
                    sku_code="BD",
                    display_name="С привязкой",
                    ozon_category_id=123,
                    ozon_type_id=456,
                )
            )
            session.commit()

            for code, sku_code, ozon_category_id, ozon_type_id in (
                ("ONLY_CAT", "OC", 123, None),
                ("ONLY_TYPE", "OT", None, 456),
            ):
                session.add(
                    CategoryProfile(
                        category_code=code,
                        sku_code=sku_code,
                        display_name=code,
                        ozon_category_id=ozon_category_id,
                        ozon_type_id=ozon_type_id,
                    )
                )
                with pytest.raises(IntegrityError):
                    session.commit()
                session.rollback()
    finally:
        engine.dispose()

