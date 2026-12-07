"""Tests for Step 2.4: hot SQLite backup (VACUUM INTO), rotation, download API, and worker queue."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.config import Settings
from backend.db.models import (
    BackgroundJob,
    Base,
    CategoryProfile,
    Item,
    OzonAccount,
    utcnow,
)
from backend.db.session import create_db_engine, create_session_factory
from backend.main import create_app
from backend.services.backup import (
    create_hot_backup,
    list_backups,
    normalize_sqlite_backup_path,
    resolve_backup_file,
    rotate_backups,
    run_startup_backup_if_due,
)
from backend.services.worker import (
    BackgroundWorker,
    DuplicateActiveJobError,
    JobExecutionContext,
    RecoveryDecision,
    cancel_active_item_jobs,
    cancel_job,
    enqueue_job,
    recover_interrupted_jobs,
)


async def _init_sqlite_db(db_path: Path):
    url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    engine = create_db_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    return engine, factory, url


async def _seed_item_and_account(factory) -> tuple[str, int]:
    async with factory() as session:
        account = OzonAccount(
            code="TS",
            name="Test Shop",
            color_hex="#2563EB",
            is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID",
            api_key_env="OZON_TEST_API_KEY",
        )
        profile = CategoryProfile(
            category_code="BK",
            sku_code="BK",
            display_name="Книги",
            ozon_category_id=200001485,
            ozon_type_id=971445087,
        )
        session.add_all([account, profile])
        await session.flush()

        item = Item(
            category_code="BK",
            title="Тестовая книга для бэкапа и очереди",
            base_title="Тестовая книга для бэкапа и очереди",
        )
        session.add(item)
        await session.commit()
        return item.id, account.id


# ============================================================================
# 1. Hot SQLite backup (VACUUM INTO), Windows normalization, 24h & rotation
# ============================================================================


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

    engine, factory, _ = await _init_sqlite_db(db_path)
    try:
        item_id, _ = await _seed_item_and_account(factory)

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
    engine, _, _ = await _init_sqlite_db(db_path)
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


# ============================================================================
# 2. Safe startup recovery & BackgroundWorker lifecycle
# ============================================================================


async def test_startup_recovery_requeues_safe_jobs_and_fails_non_idempotent_ozon_jobs(
    tmp_path: Path,
) -> None:
    """recognize_item & ozon_poll_task -> queued; ozon_upload/ozon_restore/sync -> failed."""
    db_path = tmp_path / "recovery.db"
    engine, factory, _ = await _init_sqlite_db(db_path)
    try:
        item_id, account_id = await _seed_item_and_account(factory)

        async with factory() as session:
            jobs = [
                BackgroundJob(
                    job_type="recognize_item",
                    item_id=item_id,
                    account_id=account_id,
                    status="running",
                    attempts=1,
                    started_at=utcnow(),
                    payload_json={"photos_hash": "abc123"},
                ),
                BackgroundJob(
                    job_type="ozon_poll_task",
                    item_id=item_id,
                    account_id=account_id,
                    status="running",
                    attempts=2,
                    started_at=utcnow(),
                ),
                BackgroundJob(
                    job_type="ozon_upload",
                    item_id=item_id,
                    account_id=account_id,
                    status="running",
                    attempts=1,
                    started_at=utcnow(),
                ),
                BackgroundJob(
                    job_type="ozon_restore",
                    item_id=item_id,
                    account_id=account_id,
                    status="running",
                    attempts=1,
                    started_at=utcnow(),
                ),
                BackgroundJob(
                    job_type="ozon_catalog_sync",
                    item_id=None,
                    account_id=account_id,
                    status="running",
                    attempts=1,
                    started_at=utcnow(),
                ),
            ]
            session.add_all(jobs)
            await session.commit()
            ids_by_type = {j.job_type: j.id for j in jobs}

        report = await recover_interrupted_jobs(factory)
        assert set(report.requeued_ids) == {
            ids_by_type["recognize_item"],
            ids_by_type["ozon_poll_task"],
        }
        assert set(report.failed_ids) == {
            ids_by_type["ozon_upload"],
            ids_by_type["ozon_restore"],
            ids_by_type["ozon_catalog_sync"],
        }
        assert report.reconciled_done_ids == ()

        async with factory() as session:
            rows = {
                j.job_type: j
                for j in (await session.execute(select(BackgroundJob))).scalars().all()
            }

        assert rows["recognize_item"].status == "queued"
        assert rows["recognize_item"].started_at is None
        assert rows["recognize_item"].attempts == 1

        assert rows["ozon_poll_task"].status == "queued"
        assert rows["ozon_poll_task"].started_at is None
        assert rows["ozon_poll_task"].attempts == 2

        for non_safe in ("ozon_upload", "ozon_restore", "ozon_catalog_sync"):
            assert rows[non_safe].status == "failed"
            assert rows[non_safe].finished_at is not None
            assert rows[non_safe].error_message
    finally:
        await engine.dispose()


async def test_startup_recovery_uses_ozon_reconciler_when_registered(
    tmp_path: Path,
) -> None:
    """When an Ozon reconciler is registered, interrupted upload/restore can be reconciled."""
    db_path = tmp_path / "reconcile.db"
    engine, factory, _ = await _init_sqlite_db(db_path)
    try:
        item_id, account_id = await _seed_item_and_account(factory)

        async with factory() as session:
            upload_job = BackgroundJob(
                job_type="ozon_upload",
                item_id=item_id,
                account_id=account_id,
                status="running",
                attempts=1,
                started_at=utcnow(),
            )
            restore_job = BackgroundJob(
                job_type="ozon_restore",
                item_id=item_id,
                account_id=account_id,
                status="running",
                attempts=1,
                started_at=utcnow(),
            )
            session.add_all([upload_job, restore_job])
            await session.commit()
            upload_id, restore_id = upload_job.id, restore_job.id

        async def fake_reconciler(job: BackgroundJob) -> RecoveryDecision:
            if job.job_type == "ozon_upload":
                return RecoveryDecision(action="mark_done")
            return RecoveryDecision(
                action="mark_failed",
                error_message="Требуется ручная проверка чекпоинта на Ozon",
            )

        report = await recover_interrupted_jobs(factory, reconciler=fake_reconciler)
        assert report.reconciled_done_ids == (upload_id,)
        assert report.failed_ids == (restore_id,)

        async with factory() as session:
            u_row = await session.get(BackgroundJob, upload_id)
            r_row = await session.get(BackgroundJob, restore_id)
            assert u_row is not None and u_row.status == "done"
            assert r_row is not None and r_row.status == "failed"
            assert r_row.error_message == "Требуется ручная проверка чекпоинта на Ozon"
    finally:
        await engine.dispose()


async def test_worker_lifecycle_duplicate_guard_error_and_cancellation(
    tmp_path: Path,
) -> None:
    """Worker enforces partial unique duplicate guard, runs handlers, handles failures & cancel."""
    db_path = tmp_path / "worker.db"
    engine, factory, _ = await _init_sqlite_db(db_path)
    try:
        item_id, account_id = await _seed_item_and_account(factory)

        # Duplicate active job guard
        async with factory() as session:
            first_job = await enqueue_job(
                session,
                job_type="recognize_item",
                item_id=item_id,
                account_id=account_id,
                payload={"photos_hash": "hash-1"},
            )
            with pytest.raises(DuplicateActiveJobError):
                await enqueue_job(
                    session,
                    job_type="recognize_item",
                    item_id=item_id,
                    account_id=account_id,
                    payload={"photos_hash": "hash-2"},
                )
            await session.commit()
            first_job_id = first_job.id

        # Execute first job -> done, and a failing job -> failed
        seen_payloads: list[dict[str, Any]] = []
        done_event = asyncio.Event()

        async def handle_recognize(ctx: JobExecutionContext) -> None:
            seen_payloads.append(ctx.payload)
            if ctx.payload.get("should_fail"):
                raise RuntimeError("Simulated AI error")
            done_event.set()

        settings = Settings(_env_file=None, ai_max_concurrent_jobs=2)
        worker = BackgroundWorker(
            factory,
            settings=settings,
            handlers={"recognize_item": handle_recognize},
            poll_interval_seconds=0.05,
        )
        await worker.start()
        try:
            await asyncio.wait_for(done_event.wait(), timeout=2.0)

            # Wait briefly for finalization commit
            for _ in range(40):
                async with factory() as session:
                    row = await session.get(BackgroundJob, first_job_id)
                    if row is not None and row.status == "done":
                        break
                await asyncio.sleep(0.02)

            async with factory() as session:
                row = await session.get(BackgroundJob, first_job_id)
                assert row is not None
                assert row.status == "done"
                assert row.attempts == 1
                assert row.started_at is not None
                assert row.finished_at is not None
                assert seen_payloads == [{"photos_hash": "hash-1"}]

            # Enqueue failing job now that the first one is done
            async with factory() as session:
                fail_job = await enqueue_job(
                    session,
                    job_type="recognize_item",
                    item_id=item_id,
                    account_id=account_id,
                    payload={"should_fail": True},
                )
                await session.commit()
                fail_job_id = fail_job.id

            worker.notify()
            for _ in range(40):
                async with factory() as session:
                    row = await session.get(BackgroundJob, fail_job_id)
                    if row is not None and row.status == "failed":
                        break
                await asyncio.sleep(0.02)

            async with factory() as session:
                row = await session.get(BackgroundJob, fail_job_id)
                assert row is not None
                assert row.status == "failed"
                assert row.error_message == "RuntimeError: Simulated AI error"
                assert row.finished_at is not None

            # Cancel active item jobs helper
            async with factory() as session:
                queued_job = await enqueue_job(
                    session,
                    job_type="ozon_poll_task",
                    item_id=item_id,
                    account_id=account_id,
                )
                await session.commit()
                cancelled_ids = await cancel_active_item_jobs(
                    session,
                    item_id=item_id,
                    job_type="ozon_poll_task",
                    reason="photos_changed",
                )
                await session.commit()
                assert cancelled_ids == [queued_job.id]

                cancelled_row = await session.get(BackgroundJob, queued_job.id)
                assert cancelled_row is not None
                assert cancelled_row.status == "cancelled"
                assert cancelled_row.error_message == "photos_changed"
        finally:
            await worker.stop()
    finally:
        await engine.dispose()


async def test_worker_preserves_external_cancellation_during_execution(
    tmp_path: Path,
) -> None:
    """If a job is cancelled while running, worker finalization does not overwrite it with done."""
    db_path = tmp_path / "cancel_running.db"
    engine, factory, _ = await _init_sqlite_db(db_path)
    try:
        item_id, account_id = await _seed_item_and_account(factory)

        started_event = asyncio.Event()
        release_event = asyncio.Event()

        async def slow_handler(ctx: JobExecutionContext) -> None:
            started_event.set()
            await release_event.wait()
            assert await ctx.is_cancelled() is True

        worker = BackgroundWorker(
            factory,
            settings=Settings(_env_file=None),
            handlers={"recognize_item": slow_handler},
            poll_interval_seconds=0.05,
        )
        async with factory() as session:
            job = await enqueue_job(
                session,
                job_type="recognize_item",
                item_id=item_id,
                account_id=account_id,
            )
            await session.commit()
            job_id = job.id

        await worker.start()
        try:
            await asyncio.wait_for(started_event.wait(), timeout=2.0)

            async with factory() as session:
                await cancel_job(session, job_id, reason="user_cancelled")
                await session.commit()

            release_event.set()
            await asyncio.sleep(0.15)

            async with factory() as session:
                row = await session.get(BackgroundJob, job_id)
                assert row is not None
                assert row.status == "cancelled"
                assert row.error_message == "user_cancelled"
        finally:
            await worker.stop()
    finally:
        await engine.dispose()


# ============================================================================
# 3. FastAPI Lifespan + /api/backups + /api/jobs end-to-end integration
# ============================================================================


async def test_fastapi_lifespan_startup_backup_recovery_and_api_endpoints(
    tmp_path: Path,
) -> None:
    """FastAPI lifespan creates hot backup, recovers interrupted jobs, and serves /api/jobs + /api/backups."""
    data_dir = tmp_path / "data"
    db_path = data_dir / "app.db"
    engine, factory, db_url = await _init_sqlite_db(db_path)
    try:
        item_id, account_id = await _seed_item_and_account(factory)

        # Pre-seed interrupted jobs before app startup
        async with factory() as session:
            rec_job = BackgroundJob(
                job_type="recognize_item",
                item_id=item_id,
                account_id=account_id,
                status="running",
                attempts=1,
                started_at=utcnow(),
            )
            upload_job = BackgroundJob(
                job_type="ozon_upload",
                item_id=item_id,
                account_id=account_id,
                status="running",
                attempts=1,
                started_at=utcnow(),
            )
            session.add_all([rec_job, upload_job])
            await session.commit()
            rec_id, upload_id = rec_job.id, upload_job.id
    finally:
        await engine.dispose()

    settings = Settings(
        _env_file=None,
        database_url=db_url,
        data_dir=data_dir,
        backup_keep_count=5,
        app_timezone="Europe/Moscow",
    )
    app = create_app(
        settings=settings,
        frontend_dist_dir=tmp_path / "dist",
        worker_poll_interval_seconds=0.05,
    )

    with TestClient(app) as client:
        # 1. Startup backup was created automatically in DATA_DIR/backups/
        backups_resp = client.get("/api/backups")
        assert backups_resp.status_code == 200
        backups_payload = backups_resp.json()
        assert backups_payload["keep_count"] == 5
        assert len(backups_payload["items"]) == 1
        backup_filename = backups_payload["items"][0]["filename"]
        assert backup_filename.startswith("app_") and backup_filename.endswith(".db")

        # Download latest & specific backup
        dl_latest = client.get("/api/backups/latest/download")
        assert dl_latest.status_code == 200
        assert dl_latest.content.startswith(b"SQLite format 3\x00")
        assert backup_filename in dl_latest.headers["content-disposition"]

        dl_by_name = client.get(f"/api/backups/{backup_filename}/download")
        assert dl_by_name.status_code == 200
        assert dl_by_name.content == dl_latest.content

        # Traversal / invalid filename -> 404
        assert client.get("/api/backups/not_valid.db/download").status_code == 404

        # On-demand POST /api/backups works
        manual_backup = client.post("/api/backups")
        assert manual_backup.status_code == 200
        assert manual_backup.json()["created"] is True

        # 2. Startup recovery ran before worker loop
        status_resp = client.get("/api/jobs/status")
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["running"] is True
        assert status_data["queued_count"] == 1
        assert status_data["running_count"] == 0

        jobs_resp = client.get("/api/jobs")
        assert jobs_resp.status_code == 200
        jobs_data = jobs_resp.json()
        assert jobs_data["total"] == 2
        by_id = {j["id"]: j for j in jobs_data["items"]}
        assert by_id[rec_id]["status"] == "queued"
        assert by_id[upload_id]["status"] == "failed"

        # 3. Single job fetch & cancel endpoint
        get_rec = client.get(f"/api/jobs/{rec_id}")
        assert get_rec.status_code == 200
        assert get_rec.json()["status"] == "queued"

        cancel_resp = client.post(
            f"/api/jobs/{rec_id}/cancel",
            json={"reason": "cancelled_via_api"},
        )
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["status"] == "cancelled"
        assert cancel_resp.json()["error_message"] == "cancelled_via_api"

        # Cancelling an already failed/cancelled job returns 409 Conflict
        cancel_again = client.post(f"/api/jobs/{rec_id}/cancel")
        assert cancel_again.status_code == 409

        # Unknown job returns 404
        assert client.get("/api/jobs/999999").status_code == 404

