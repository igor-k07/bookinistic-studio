"""Add editable defect warning text for category annotation templates."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_annotation_defect_warning"
down_revision = "0010_shift_activity_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "category_profiles",
        sa.Column(
            "annotation_defect_warning",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
    )


def downgrade() -> None:
    op.drop_column("category_profiles", "annotation_defect_warning")
