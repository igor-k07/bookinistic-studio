"""Allow managing category profiles: active toggle and optional Ozon binding."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014_category_management"
down_revision = "0013_sku_min_digits"
branch_labels = None
depends_on = None

CONSTRAINT_NAME = "ck_category_profiles_ozon_binding_pair"
CONSTRAINT_CONDITION = (
    "(ozon_category_id IS NULL AND ozon_type_id IS NULL) "
    "OR (ozon_category_id IS NOT NULL AND ozon_type_id IS NOT NULL "
    "AND ozon_category_id > 0 AND ozon_type_id > 0)"
)


def _run_with_sqlite_fk_guard(action) -> None:
    if op.get_context().dialect.name != "sqlite":
        action()
        return

    with op.get_context().autocommit_block():
        connection = op.get_bind()
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                action()
                if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
                    raise RuntimeError("Category management migration found broken foreign keys")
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
                "is_active",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            )
        )
        batch.alter_column(
            "ozon_category_id",
            existing_type=sa.BigInteger(),
            nullable=True,
        )
        batch.alter_column(
            "ozon_type_id",
            existing_type=sa.BigInteger(),
            nullable=True,
        )
        batch.create_check_constraint(
            op.f(CONSTRAINT_NAME),
            CONSTRAINT_CONDITION,
        )


def _apply_downgrade() -> None:
    with op.batch_alter_table("category_profiles") as batch:
        batch.drop_constraint(op.f(CONSTRAINT_NAME), type_="check")
        batch.alter_column(
            "ozon_type_id",
            existing_type=sa.BigInteger(),
            nullable=False,
        )
        batch.alter_column(
            "ozon_category_id",
            existing_type=sa.BigInteger(),
            nullable=False,
        )
        batch.drop_column("is_active")


def upgrade() -> None:
    _run_with_sqlite_fk_guard(_apply_upgrade)


def downgrade() -> None:
    _run_with_sqlite_fk_guard(_apply_downgrade)

