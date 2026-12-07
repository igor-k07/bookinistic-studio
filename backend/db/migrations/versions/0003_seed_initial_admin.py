"""Seed the initial employee profile for PIN login."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_seed_initial_admin"
down_revision = "0002_items_fts_search"
branch_labels = None
depends_on = None


def upgrade() -> None:
    users = sa.table(
        "users",
        sa.column("name", sa.String),
        sa.column("role", sa.String),
        sa.column("is_active", sa.Boolean),
    )
    active_admin_exists = sa.select(users.c.role).where(
        users.c.role == "admin", users.c.is_active.is_(True)
    ).exists()
    op.execute(
        users.insert().from_select(
            ["name", "role", "is_active"],
            sa.select(
                sa.literal("Администратор"), sa.literal("admin"), sa.true()
            ).where(~active_admin_exists),
        )
    )


def downgrade() -> None:
    # The seeded profile can be in use and referenced by authorship records.
    pass
