"""Separate employee shift activity timestamp from technical Ozon sync updates."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "0010_shift_activity_at"
down_revision = "0009_publication"
branch_labels = None
depends_on = None


def _parse_json_dict(raw: object) -> dict | None:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _parse_utc_datetime(raw: object) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _chunked(values: list[str], size: int = 500) -> Iterator[list[str]]:
    for index in range(0, len(values), size):
        yield values[index : index + size]


def upgrade() -> None:
    op.add_column(
        "items",
        sa.Column("shift_activity_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_items_deleted_shift_activity",
        "items",
        ["deleted_at", "shift_activity_at"],
        unique=False,
    )

    # 1. Local/working items that Ozon catalog sync never creates or modifies:
    #    preserve their `updated_at` as employee shift activity.
    op.execute(
        sa.text(
            "UPDATE items "
            "SET shift_activity_at = updated_at "
            "WHERE workflow_status IN ('draft', 'recognizing', 'review', 'error', 'ozon_processing') "
            "OR NOT EXISTS ("
            "    SELECT 1 FROM ozon_listings l "
            "    WHERE l.item_id = items.id AND l.ozon_product_id IS NOT NULL"
            ") "
            "OR EXISTS ("
            "    SELECT 1 FROM ozon_listings l "
            "    WHERE l.item_id = items.id "
            "      AND ("
            "          l.ozon_status IN ('draft', 'processing', 'error') "
            "          OR l.restore_stage <> 'none' "
            "          OR l.pending_offer_id IS NOT NULL"
            "      )"
            ")"
        )
    )

    # 2. Published/stable Ozon items with recorded Studio activity:
    #    use authentic activity timestamps rather than technical Ozon sync `updated_at`.
    for expr, table, extra in (
        ("MAX(src.created_at)", "work_log", ""),
        ("MAX(src.created_at)", "sku_allocations", ""),
        ("MAX(COALESCE(src.finished_at, src.created_at))", "background_jobs", ""),
        ("MAX(src.created_at)", "item_photos", " AND src.photo_role <> 'ozon_remote'"),
    ):
        subquery = f"SELECT {expr} FROM {table} src WHERE src.item_id = items.id{extra}"
        ids_subquery = f"SELECT src.item_id FROM {table} src WHERE src.item_id IS NOT NULL{extra}"
        op.execute(
            sa.text(
                f"UPDATE items SET shift_activity_at = ({subquery}) "
                f"WHERE items.id IN ({ids_subquery}) "
                f"AND ({subquery}) IS NOT NULL "
                f"AND (shift_activity_at IS NULL OR shift_activity_at < ({subquery}))"
            )
        )

    # 3. Stable Ozon items (both imported and previously published) that had local
    #    unpublished manual edits via PATCH/select after the last technical sync.
    #    Strict Option A: only adopt `items.updated_at` when no listing has a
    #    technical sync at or after `items.updated_at` (`synced_at IS NULL` or
    #    `items.updated_at > max(listing.synced_at, listing.updated_at)`), so
    #    technical Ozon syncs never pull yesterday's edits into Today's shift.
    conn = op.get_bind()
    candidates = conn.execute(
        sa.text(
            "SELECT id, field_meta_json, shift_activity_at, updated_at FROM items "
            "WHERE CAST(field_meta_json AS TEXT) LIKE '%has_unpublished_changes%'"
        )
    ).all()
    pending_by_id: dict[str, datetime] = {}
    for row in candidates:
        if (_parse_json_dict(row.field_meta_json) or {}).get("has_unpublished_changes") is not True:
            continue
        item_updated = _parse_utc_datetime(row.updated_at)
        if item_updated is None:
            continue
        current_shift = _parse_utc_datetime(row.shift_activity_at)
        if current_shift is None or current_shift < item_updated:
            pending_by_id[row.id] = item_updated

    if pending_by_id:
        listings_table = sa.table(
            "ozon_listings",
            sa.column("item_id", sa.String),
            sa.column("synced_at", sa.DateTime(timezone=True)),
            sa.column("updated_at", sa.DateTime(timezone=True)),
        )
        sync_boundary_by_item: dict[str, datetime] = {}
        for batch in _chunked(list(pending_by_id)):
            listing_rows = conn.execute(
                sa.select(
                    listings_table.c.item_id,
                    listings_table.c.synced_at,
                    listings_table.c.updated_at,
                ).where(
                    listings_table.c.item_id.in_(batch),
                    listings_table.c.synced_at.is_not(None),
                )
            ).all()
            for row in listing_rows:
                synced_at = _parse_utc_datetime(row.synced_at)
                if synced_at is None:
                    continue
                listing_updated = _parse_utc_datetime(row.updated_at)
                boundary = synced_at if listing_updated is None else max(synced_at, listing_updated)
                prev = sync_boundary_by_item.get(row.item_id)
                if prev is None or boundary > prev:
                    sync_boundary_by_item[row.item_id] = boundary

        unpublished_ids = [
            item_id
            for item_id, item_updated in pending_by_id.items()
            if (boundary := sync_boundary_by_item.get(item_id)) is None or item_updated > boundary
        ]
        if unpublished_ids:
            items_table = sa.table(
                "items",
                sa.column("id", sa.String),
                sa.column("shift_activity_at", sa.DateTime(timezone=True)),
                sa.column("updated_at", sa.DateTime(timezone=True)),
            )
            for batch in _chunked(unpublished_ids):
                conn.execute(
                    items_table.update()
                    .where(items_table.c.id.in_(batch))
                    .values(shift_activity_at=items_table.c.updated_at)
                )


def downgrade() -> None:
    op.drop_index("ix_items_deleted_shift_activity", table_name="items")
    op.drop_column("items", "shift_activity_at")
