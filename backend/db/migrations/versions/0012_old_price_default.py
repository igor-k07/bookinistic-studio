"""Default new cabinets to 20 percent without rewriting saved markups."""

import sqlalchemy as sa
from alembic import op

revision = "0012_old_price_default"
down_revision = "0011_annotation_defect_warning"
branch_labels = None
depends_on = None


def change_default(value: int) -> None:
    def alter() -> None:
        with op.batch_alter_table("ozon_accounts") as batch:
            batch.alter_column("old_price_markup_pct", existing_type=sa.Integer(),
                               existing_nullable=False, server_default=sa.text(str(value)))

    if op.get_context().dialect.name != "sqlite":
        alter()
        return

    # As in 0005, prevent FK actions when SQLite replaces the parent table.
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                alter()
                if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
                    raise RuntimeError("Account migration found broken foreign keys")
                connection.exec_driver_sql("COMMIT")
            except Exception:
                connection.exec_driver_sql("ROLLBACK")
                raise
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def upgrade() -> None:
    change_default(20)


def downgrade() -> None:
    change_default(25)
