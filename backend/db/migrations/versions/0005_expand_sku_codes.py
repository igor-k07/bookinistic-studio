"""Allow variable-length shop and category codes without changing issued SKUs."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_expand_sku_codes"
down_revision = "0004_seed_ozon_settings"
branch_labels = None
depends_on = None

CODES = (
    ("ozon_accounts", "code", "ck_ozon_accounts_code_two_chars", "length(trim(code)) = 2"),
    ("category_profiles", "sku_code", "ck_category_profiles_sku_code_len_1_to_2",
     "length(trim(sku_code)) BETWEEN 1 AND 2"),
)
CODE_LENGTH = 39


def change_codes(*, expand: bool) -> None:
    for table, field, legacy_name, legacy_condition in CODES:
        current_name = f"ck_{table}_{field}_length"
        current_condition = f"length(trim({field})) BETWEEN 1 AND {CODE_LENGTH}"
        if op.get_context().dialect.name == "sqlite":
            constraints = sa.inspect(op.get_bind()).get_check_constraints(table)
            target_name = current_name if expand else legacy_name
            if any(constraint["name"] == target_name for constraint in constraints):
                continue
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(op.f(legacy_name if expand else current_name), type_="check")
            batch.alter_column(
                field,
                existing_type=sa.String(2 if expand else CODE_LENGTH),
                type_=sa.String(CODE_LENGTH if expand else 2),
                existing_nullable=False,
            )
            batch.create_check_constraint(
                op.f(current_name if expand else legacy_name),
                current_condition if expand else legacy_condition,
            )


def migrate_codes(*, expand: bool) -> None:
    if op.get_context().dialect.name != "sqlite":
        if not expand:
            for table, _, _, legacy_condition in CODES:
                # A PostgreSQL VARCHAR type change can truncate on an explicit cast.
                op.execute(sa.text(f"""
                    DO $$
                    BEGIN
                        IF EXISTS (SELECT 1 FROM {table} WHERE NOT ({legacy_condition})) THEN
                            RAISE EXCEPTION 'Existing codes in {table} exceed the old format';
                        END IF;
                    END $$;
                """))
        change_codes(expand=expand)
        return

    # SQLite's batch rebuild drops referenced tables before renaming their
    # copies. Suspend FK actions on this migration connection, then check every
    # reference inside the rebuild transaction before committing.
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                change_codes(expand=expand)
                if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
                    raise RuntimeError("SKU code migration found broken foreign keys")
                connection.exec_driver_sql("COMMIT")
            except Exception:
                connection.exec_driver_sql("ROLLBACK")
                raise
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def upgrade() -> None:
    migrate_codes(expand=True)


def downgrade() -> None:
    migrate_codes(expand=False)
