"""Log updates separately and make the local price warning configurable."""

import sqlalchemy as sa
from alembic import op

revision = "0009_publication"
down_revision = "0008_require_intake_fields"
branch_labels = None
depends_on = None


def _operations(include_update: bool) -> None:
    name = op.f("ck_work_log_valid_operation_type")
    values = "'create', 'restore_renamed', 'restore_kept_sku'"
    if include_update:
        values += ", 'update'"
    with op.batch_alter_table("work_log") as batch:
        batch.drop_constraint(name, type_="check")
        batch.create_check_constraint(name, f"operation_type IN ({values})")


def upgrade() -> None:
    _operations(True)
    op.add_column("ozon_accounts", sa.Column("price_warning_pct", sa.Integer, nullable=False, server_default="50"))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM work_log WHERE operation_type = 'update'")):
        raise RuntimeError("В журнале есть обновления карточек. Откат потеряет историю операций.")
    _operations(False)
    op.drop_column("ozon_accounts", "price_warning_pct")
