"""Create `items_fts` SQLite FTS5 virtual table + sync triggers (and PG GIN index).

Revision ID: 0002_items_fts_search
Revises: 0001_initial_schema
Create Date: 2026-12-07 01:35:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from backend.db.search import (
    SQLITE_FTS_CREATE_TABLE_SQL,
    SQLITE_FTS_DROP_SQL_STATEMENTS,
    SQLITE_FTS_TRIGGER_AD_SQL,
    SQLITE_FTS_TRIGGER_AI_SQL,
    SQLITE_FTS_TRIGGER_AU_SQL,
)

revision: str = "0002_items_fts_search"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Provision full-text search index synchronized with `items.search_text`."""
    dialect_name = op.get_bind().dialect.name

    if dialect_name == "sqlite":
        op.execute(SQLITE_FTS_CREATE_TABLE_SQL)
        op.execute(
            "INSERT INTO items_fts (item_id, search_text) "
            "SELECT id, COALESCE(search_text, '') FROM items"
        )
        op.execute(SQLITE_FTS_TRIGGER_AI_SQL)
        op.execute(SQLITE_FTS_TRIGGER_AU_SQL)
        op.execute(SQLITE_FTS_TRIGGER_AD_SQL)
    elif dialect_name == "postgresql":
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_items_search_text_fts "
            "ON items USING gin (to_tsvector('simple', search_text))"
        )


def downgrade() -> None:
    """Drop full-text search triggers and virtual table / GIN index."""
    dialect_name = op.get_bind().dialect.name

    if dialect_name == "sqlite":
        for stmt in SQLITE_FTS_DROP_SQL_STATEMENTS:
            op.execute(stmt)
    elif dialect_name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_items_search_text_fts")

