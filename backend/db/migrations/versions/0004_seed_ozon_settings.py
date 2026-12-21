"""Seed editable test settings and the attribute metadata recorded in Step 1.2."""

from __future__ import annotations

import json
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0004_seed_ozon_settings"
down_revision = "0003_seed_initial_admin"
branch_labels = None
depends_on = None

PROFILE_NAMES = {
    "BK": "Книги",
    "MG": "Журналы",
    "VN": "Винил",
    "CS": "Кассеты",
    "CD": "Диски",
}
PROFILE_JSON_COLUMNS = (
    "epoch_rules_json", "subtype_profiles_json", "size_presets_json", "price_presets_json",
    "defect_chips_json", "title_rules_json", "constants_json", "fallbacks_json",
    "field_rules_json", "attribute_mapping_json",
)
ATTRIBUTE_COLUMNS = (
    ("attribute_id", sa.BigInteger),
    ("name", sa.String),
    ("attr_type", sa.String),
    ("is_required", sa.Boolean),
    ("is_collection", sa.Boolean),
    ("max_value_count", sa.Integer),
    ("is_aspect", sa.Boolean),
    ("category_dependent", sa.Boolean),
    ("attribute_complex_id", sa.BigInteger),
    ("complex_is_collection", sa.Boolean),
    ("dictionary_id", sa.BigInteger),
)


def target(category: int, kind: int) -> dict[str, int]:
    return {"ozon_category_id": category, "ozon_type_id": kind}


def epochs(kind: int) -> dict:
    return {
        "default": target(200001485, kind),
        "ranges": [
            {"max_year": 1941, **target(200001486, kind)},
            {"min_year": 1942, "max_year": 2010, **target(200001485, kind)},
            {"min_year": 2011, **target(200001483, kind)},
        ],
    }


def seed_account() -> None:
    accounts = sa.table(
        "ozon_accounts", sa.column("code", sa.String), sa.column("name", sa.String),
        sa.column("color_hex", sa.String), sa.column("is_test", sa.Boolean),
        sa.column("client_id_env", sa.String), sa.column("api_key_env", sa.String),
        sa.column("old_price_markup_pct", sa.Integer),
    )
    existing = sa.select(accounts.c.code).where(
        sa.or_(accounts.c.code == "TS", accounts.c.is_test.is_(True))
    ).exists()
    op.execute(accounts.insert().from_select(
        ["code", "name", "color_hex", "is_test", "client_id_env", "api_key_env", "old_price_markup_pct"],
        sa.select(
            sa.literal("TS"), sa.literal("Тестовый кабинет"), sa.literal("#334EAD"), sa.true(),
            sa.literal("OZON_TEST_CLIENT_ID"), sa.literal("OZON_TEST_API_KEY"), sa.literal(20),
        ).where(~existing),
    ))


def seed_literal(value: object, kind: sa.types.TypeEngine):
    context = op.get_context()
    if context.as_sql and isinstance(kind, sa.JSON):
        literal = sa.literal(json.dumps(value, ensure_ascii=False))
        return sa.cast(literal, kind) if context.dialect.name == "postgresql" else literal
    return sa.literal(value, type_=kind)


def seed_profiles() -> None:
    profiles = sa.table(
        "category_profiles", sa.column("category_code", sa.String),
        sa.column("sku_code", sa.String), sa.column("display_name", sa.String),
        sa.column("ozon_category_id", sa.BigInteger), sa.column("ozon_type_id", sa.BigInteger),
        *(sa.column(name, sa.JSON) for name in PROFILE_JSON_COLUMNS),
    )
    data = {
        "BK": {
            **target(200001485, 971445087),
            "epoch_rules_json": epochs(971445087),
            "fallbacks_json": {"85": {"dictionary_value_id": 126745801}, "4182": "Не указан",
                               "4184": "978-5-0000-0000-0"},
        },
        "MG": {**target(200001485, 971445088), "epoch_rules_json": epochs(971445088)},
        "VN": {**target(46590429, 971888493), "constants_json": {"23536": "false"}},
        "CS": {
            **target(46590429, 392547272),
            "constants_json": {"23536": "false", "9300": "Audio MC (кассета)"},
            "subtype_profiles_json": {
                "CS_vhs": {**target(46590429, 392638730), "constants_json": {"9300": "VHS (видеокассета)"}},
                "CS_blank_audio": target(17028647, 970892542),
                "CS_blank_video": target(17028647, 970892543),
            },
        },
        "CD": {
            **target(46590429, 392547272),
            "constants_json": {"23536": "false", "9300": "CD"},
            "subtype_profiles_json": {"CD_film": target(46590429, 392638730)},
        },
    }
    for code, values in data.items():
        row = dict.fromkeys(PROFILE_JSON_COLUMNS, {})
        row.update(size_presets_json=[], price_presets_json=[], defect_chips_json=[])
        row.update(values, category_code=code, sku_code=code, display_name=PROFILE_NAMES[code])
        existing = sa.select(profiles.c.category_code).where(profiles.c.category_code == code).exists()
        op.execute(profiles.insert().from_select(
            list(row),
            sa.select(*(seed_literal(value, profiles.c[name].type) for name, value in row.items()))
            .where(~existing),
        ))


def seed_attributes() -> None:
    # Compact snapshot of docs/ozon-samples/01_attributes_*.json. Keeping the projection
    # next to the migration makes replay independent of later edits to the probe fixtures.
    file = Path(__file__).with_name("0004_ozon_attributes.json")
    groups = json.loads(file.read_text(encoding="utf-8"))
    attributes = sa.table(
        "ozon_category_attributes",
        sa.column("ozon_category_id", sa.BigInteger), sa.column("ozon_type_id", sa.BigInteger),
        *(sa.column(name, kind) for name, kind in ATTRIBUTE_COLUMNS),
    )
    connection = op.get_bind()
    offline = op.get_context().as_sql
    for group in groups:
        category = group["ozon_category_id"]
        kind = group["ozon_type_id"]
        pair = (attributes.c.ozon_category_id == category) & (attributes.c.ozon_type_id == kind)
        if offline:
            for values in group["attributes"]:
                row = dict(zip((name for name, _ in ATTRIBUTE_COLUMNS), values, strict=True))
                row.update(ozon_category_id=category, ozon_type_id=kind)
                exists = sa.select(attributes.c.attribute_id).where(
                    pair, attributes.c.attribute_id == row["attribute_id"]
                ).exists()
                op.execute(attributes.insert().from_select(list(row), sa.select(
                    *(sa.literal(value) for value in row.values())
                ).where(~exists)))
            continue
        existing_ids = set(connection.scalars(sa.select(attributes.c.attribute_id).where(pair)))
        rows = [
            dict(zip((name for name, _ in ATTRIBUTE_COLUMNS), values, strict=True),
                 ozon_category_id=category, ozon_type_id=kind)
            for values in group["attributes"]
            if values[0] not in existing_ids
        ]
        if rows:
            connection.execute(attributes.insert(), rows)


def upgrade() -> None:
    seed_account()
    seed_profiles()
    seed_attributes()


def downgrade() -> None:
    # Settings and cached metadata may already have been edited or used by catalog records.
    pass
