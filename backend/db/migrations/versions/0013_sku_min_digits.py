"""Add shared per-category minimum SKU digit width and history while preserving active pools."""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0013_sku_min_digits"
down_revision = "0012_old_price_default"
branch_labels = None
depends_on = None

FOUR_DIGIT_CATEGORIES = ("MG", "VN", "CS", "CD")
CONSTRAINT_NAME = "ck_category_profiles_sku_min_digits_range"
CONSTRAINT_CONDITION = "sku_min_digits BETWEEN 1 AND 10"


def _json_literal(value: object) -> sa.sql.elements.ColumnElement[object]:
    context = op.get_context()
    if context.as_sql:
        literal = sa.literal(json.dumps(value, ensure_ascii=False))
        return sa.cast(literal, sa.JSON()) if context.dialect.name == "postgresql" else literal
    return sa.literal(value, type_=sa.JSON())


def _run_with_sqlite_fk_guard(action) -> None:
    if op.get_context().dialect.name != "sqlite":
        action()
        return

    # SQLite batch table rebuild recreates the parent table; suspend FK actions
    # inside an explicit transaction and verify integrity before committing.
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                action()
                if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
                    raise RuntimeError("SKU min digits migration found broken foreign keys")
                connection.exec_driver_sql("COMMIT")
            except Exception:
                connection.exec_driver_sql("ROLLBACK")
                raise
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def _apply_upgrade() -> None:
    with op.batch_alter_table("category_profiles") as batch:
        batch.add_column(
            sa.Column(
                "sku_min_digits",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("5"),
            )
        )
        batch.add_column(
            sa.Column(
                "sku_previous_min_digits_json",
                sa.JSON(),
                nullable=True,
            )
        )
        batch.create_check_constraint(
            op.f(CONSTRAINT_NAME),
            CONSTRAINT_CONDITION,
        )

    profiles = sa.table(
        "category_profiles",
        sa.column("category_code", sa.String),
        sa.column("sku_min_digits", sa.Integer),
        sa.column("sku_previous_min_digits_json", sa.JSON),
    )
    counters = sa.table(
        "sku_counters",
        sa.column("category_code", sa.String),
        sa.column("pool_mode_enabled", sa.Boolean),
        sa.column("pool_start", sa.Integer),
        sa.column("pool_end", sa.Integer),
        sa.column("last_number", sa.Integer),
    )
    active_pool_exists = sa.exists(
        sa.select(sa.literal(1)).where(
            counters.c.category_code == profiles.c.category_code,
            counters.c.pool_mode_enabled.is_(True),
            counters.c.pool_start.is_not(None),
            counters.c.pool_end.is_not(None),
            counters.c.pool_end > counters.c.last_number,
        )
    )
    op.execute(
        profiles.update()
        .where(
            profiles.c.category_code.in_(FOUR_DIGIT_CATEGORIES),
            ~active_pool_exists,
        )
        .values(
            sku_min_digits=4,
            sku_previous_min_digits_json=_json_literal([5]),
        )
    )
    op.execute(
        profiles.update()
        .where(
            profiles.c.category_code.in_(FOUR_DIGIT_CATEGORIES),
            active_pool_exists,
        )
        .values(
            sku_previous_min_digits_json=_json_literal([4]),
        )
    )


def _apply_downgrade() -> None:
    with op.batch_alter_table("category_profiles") as batch:
        batch.drop_constraint(op.f(CONSTRAINT_NAME), type_="check")
        batch.drop_column("sku_previous_min_digits_json")
        batch.drop_column("sku_min_digits")


def upgrade() -> None:
    _run_with_sqlite_fk_guard(_apply_upgrade)


def downgrade() -> None:
    _run_with_sqlite_fk_guard(_apply_downgrade)

