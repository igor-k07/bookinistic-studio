"""Tests for hot SQLite backup (`VACUUM INTO`), Windows path normalization, 24h interval, and rotation."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from backend.services.backup import (
    BackupResult,
    BackupScheduler,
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


async def test_backup_scheduler_creates_next_day_backup_without_restart(
    tmp_path: Path,
) -> None:
    """Periodic BackupScheduler creates a new daily backup when server stays up > 24h."""
    db_path = tmp_path / "app.db"
    backups_dir = tmp_path / "backups"
    engine, _, _ = await init_sqlite_db(db_path)
    try:
        day1 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
        first = await run_startup_backup_if_due(engine, backups_dir, now=day1)
        assert first.created is True
        assert first.backup is not None
        os.utime(first.backup.path, (day1.timestamp(), day1.timestamp()))

        # Simulate clock advancing > 24h while the server keeps running without restart
        day2 = day1 + timedelta(hours=25)
        created_event = asyncio.Event()
        observed: list[BackupResult] = []

        def _on_result(res: BackupResult) -> None:
            observed.append(res)
            created_event.set()

        scheduler = BackupScheduler(
            engine,
            backups_dir,
            check_interval_seconds=0.02,
            now_provider=lambda: day2,
            on_result=_on_result,
        )
        scheduler.start()
        assert scheduler.is_running is True
        try:
            await asyncio.wait_for(created_event.wait(), timeout=2.0)
        finally:
            await scheduler.stop()

        assert scheduler.is_running is False
        assert len(observed) == 1
        assert observed[0].created is True
        assert observed[0].backup is not None
        assert observed[0].backup.filename == "app_2026-12-08.db"
        assert [b.filename for b in list_backups(backups_dir)] == [
            "app_2026-12-08.db",
            "app_2026-12-07.db",
        ]
    finally:
        await engine.dispose()


async def test_backup_due_at_exact_24h_boundary_does_not_skip_calendar_day(
    tmp_path: Path,
) -> None:
    """A backup at 23:30 on Dec 7 is due at 23:30 on Dec 8 (exact 24h), never skipping Dec 8."""
    db_path = tmp_path / "app.db"
    backups_dir = tmp_path / "backups"
    engine, _, _ = await init_sqlite_db(db_path)
    try:
        # 2026-12-07 23:30 Europe/Moscow == 2026-12-07 20:30 UTC
        dec7_2330_utc = datetime(2026, 12, 7, 20, 30, tzinfo=UTC)
        first = await run_startup_backup_if_due(
            engine,
            backups_dir,
            timezone_name="Europe/Moscow",
            now=dec7_2330_utc,
        )
        assert first.created is True
        assert first.backup is not None
        assert first.backup.filename == "app_2026-12-07.db"
        os.utime(first.backup.path, (dec7_2330_utc.timestamp(), dec7_2330_utc.timestamp()))

        # 20 minutes before the 24h boundary, scheduler caps its sleep to 20 min (not 60 min)
        dec8_2310_utc = dec7_2330_utc + timedelta(hours=23, minutes=40)
        scheduler = BackupScheduler(
            engine,
            backups_dir,
            timezone_name="Europe/Moscow",
            check_interval_seconds=3600.0,
            now_provider=lambda: dec8_2310_utc,
        )
        assert scheduler._compute_wait_seconds() == 1200.0

        # At exact 24h boundary (2026-12-08 23:30 MSK), Dec 8 backup is created on Dec 8
        dec8_2330_utc = dec7_2330_utc + timedelta(hours=24)
        second = await run_startup_backup_if_due(
            engine,
            backups_dir,
            timezone_name="Europe/Moscow",
            now=dec8_2330_utc,
        )
        assert second.created is True
        assert second.backup is not None
        assert second.backup.filename == "app_2026-12-08.db"
        assert [b.filename for b in list_backups(backups_dir)] == [
            "app_2026-12-08.db",
            "app_2026-12-07.db",
        ]
    finally:
        await engine.dispose()


async def test_concurrent_manual_and_automatic_backups_do_not_collide(
    tmp_path: Path,
) -> None:
    """Simultaneous manual and automatic backups serialize cleanly without FileNotFoundError."""
    db_path = tmp_path / "app.db"
    backups_dir = tmp_path / "backups"
    engine, factory, _ = await init_sqlite_db(db_path)
    try:
        item_id, _ = await seed_item_and_account(factory)
        now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)

        # Run manual + automatic + second manual concurrently
        results = await asyncio.gather(
            create_hot_backup(engine, backups_dir, timezone_name="Europe/Moscow", now=now),
            run_startup_backup_if_due(engine, backups_dir, timezone_name="Europe/Moscow", now=now),
            create_hot_backup(engine, backups_dir, timezone_name="Europe/Moscow", now=now),
        )
        assert results[0].created is True
        assert results[2].created is True
        # Automatic check either ran first and created, or ran after manual and skipped cleanly
        assert results[1].created in (True, False)
        if not results[1].created:
            assert results[1].skipped_reason == "recent_backup_exists"

        # No leftover .tmp files and final backup is valid SQLite
        assert list(backups_dir.glob("*.tmp")) == []
        backups = list_backups(backups_dir)
        assert [b.filename for b in backups] == ["app_2026-12-07.db"]
        with sqlite3.connect(backups[0].path) as conn:
            row = conn.execute("SELECT id FROM items WHERE id = ?", (item_id,)).fetchone()
        assert row == (item_id,)
    finally:
        await engine.dispose()

