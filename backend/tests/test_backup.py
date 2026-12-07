"""Tests for hot SQLite backup (`VACUUM INTO`), Windows path normalization, 24h interval, and rotation."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from backend.services.backup import (
    create_hot_backup,
    list_backups,
    normalize_sqlite_backup_path,
    resolve_backup_file,
    rotate_backups,
    run_startup_backup_if_due,
)
from backend.tests.factories import init_sqlite_db, seed_item_and_account


def test_normalize_sqlite_backup_path_handles_windows_backslashes_and_quotes(
    tmp_path: Path,
) -> None:
    """Windows paths with backslashes, Cyrillic, and apostrophes are POSIX-normalized."""
    win_raw = r"C:\Users\Офис\Ozon's Studio\data\backups\app_2026-12-07.db.tmp"
    normalized = normalize_sqlite_backup_path(win_raw)
    assert normalized == "C:/Users/Офис/Ozon''s Studio/data/backups/app_2026-12-07.db.tmp"
    assert "\\" not in normalized

    local_path = tmp_path / "dir's" / "app_2026-12-07.db.tmp"
    normalized_local = normalize_sqlite_backup_path(local_path)
    assert "\\" not in normalized_local
    assert "dir''s/app_2026-12-07.db.tmp" in normalized_local


async def test_hot_backup_creates_consistent_sqlite_copy_and_cleans_temp_files(
    tmp_path: Path,
) -> None:
    """VACUUM INTO produces a readable SQLite copy and removes stale .tmp files."""
    db_path = tmp_path / "app.db"
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir(parents=True)
    stale_tmp = backups_dir / "app_2026-12-01.db.tmp"
    stale_tmp.write_bytes(b"partial-garbage")

    engine, factory, _ = await init_sqlite_db(db_path)
    try:
        item_id, _ = await seed_item_and_account(factory)

        fixed_now = datetime(2026, 12, 7, 10, 30, tzinfo=UTC)
        result = await create_hot_backup(
            engine,
            backups_dir,
            keep_count=14,
            timezone_name="Europe/Moscow",
            now=fixed_now,
        )

        assert result.created is True
        assert result.backup is not None
        assert result.backup.filename == "app_2026-12-07.db"
        assert result.backup.path == backups_dir / "app_2026-12-07.db"
        assert result.backup.path.is_file()
        assert result.backup.size_bytes > 0
        assert stale_tmp in result.cleaned_temp_files
        assert not stale_tmp.exists()
        assert not (backups_dir / "app_2026-12-07.db.tmp").exists()

        # Verify the backup file is a valid standalone SQLite database with our seeded row
        with sqlite3.connect(result.backup.path) as conn:
            row = conn.execute(
                "SELECT id, title FROM items WHERE id = ?",
                (item_id,),
            ).fetchone()
        assert row == (item_id, "Тестовая книга для бэкапа и очереди")
    finally:
        await engine.dispose()


async def test_startup_backup_respects_24_hour_interval_and_non_sqlite_noop(
    tmp_path: Path,
) -> None:
    """Startup backup skips when latest backup is <24h old and runs when >24h old."""
    db_path = tmp_path / "app.db"
    backups_dir = tmp_path / "backups"
    engine, _, _ = await init_sqlite_db(db_path)
    try:
        t0 = datetime(2026, 12, 6, 8, 0, tzinfo=UTC)
        first = await run_startup_backup_if_due(
            engine,
            backups_dir,
            keep_count=14,
            timezone_name="Europe/Moscow",
            now=t0,
        )
        assert first.created is True
        assert first.backup is not None
        # Set mtime explicitly to t0
        os.utime(first.backup.path, (t0.timestamp(), t0.timestamp()))

        # 23 hours later -> skipped
        t23 = t0 + timedelta(hours=23)
        second = await run_startup_backup_if_due(
            engine,
            backups_dir,
            keep_count=14,
            timezone_name="Europe/Moscow",
            now=t23,
        )
        assert second.created is False
        assert second.skipped_reason == "recent_backup_exists"
        assert second.backup is not None
        assert second.backup.filename == "app_2026-12-06.db"

        # 25 hours later -> creates a new backup for the next day
        t25 = t0 + timedelta(hours=25)
        third = await run_startup_backup_if_due(
            engine,
            backups_dir,
            keep_count=14,
            timezone_name="Europe/Moscow",
            now=t25,
        )
        assert third.created is True
        assert third.backup is not None
        assert third.backup.filename == "app_2026-12-07.db"
        assert len(list_backups(backups_dir)) == 2
    finally:
        await engine.dispose()

    # Non-SQLite dialect (PostgreSQL) is a safe no-op
    fake_pg_engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    pg_res = await run_startup_backup_if_due(
        fake_pg_engine,  # type: ignore[arg-type]
        backups_dir,
    )
    assert pg_res.created is False
    assert pg_res.skipped_reason == "non_sqlite"


def test_rotate_backups_keeps_newest_n_and_ignores_unrelated_files(
    tmp_path: Path,
) -> None:
    """Rotation keeps the newest `BACKUP_KEEP_COUNT` backups and leaves unrelated files alone."""
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()

    for day in range(1, 8):
        path = backups_dir / f"app_2026-12-0{day}.db"
        path.write_bytes(b"SQLite format 3\x00")
        ts = datetime(2026, 12, day, 12, 0, tzinfo=UTC).timestamp()
        os.utime(path, (ts, ts))

    unrelated = backups_dir / "notes.txt"
    unrelated.write_text("keep me", encoding="utf-8")

    deleted = rotate_backups(backups_dir, keep_count=3)
    assert [p.name for p in deleted] == [
        "app_2026-12-04.db",
        "app_2026-12-03.db",
        "app_2026-12-02.db",
        "app_2026-12-01.db",
    ]
    remaining = [b.filename for b in list_backups(backups_dir)]
    assert remaining == [
        "app_2026-12-07.db",
        "app_2026-12-06.db",
        "app_2026-12-05.db",
    ]
    assert unrelated.is_file()

    # Path traversal checks
    assert resolve_backup_file(backups_dir, "app_2026-12-07.db") == (
        backups_dir / "app_2026-12-07.db"
    ).resolve()
    assert resolve_backup_file(backups_dir, "../notes.txt") is None
    assert resolve_backup_file(backups_dir, "notes.txt") is None

