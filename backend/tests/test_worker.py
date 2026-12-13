"""Tests for safe startup recovery, BackgroundWorker lifecycle, and FastAPI lifespan /api/jobs + /api/backups."""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.config import Settings
from backend.db.models import BackgroundJob, Item, utcnow
from backend.main import create_app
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
from backend.tests.factories import DbEnv, init_sqlite_db, seed_item_and_account


# ============================================================================
# 1. Safe startup recovery & BackgroundWorker lifecycle
# ============================================================================


async def test_startup_recovery_requeues_safe_jobs_and_fails_non_idempotent_ozon_jobs(
    tmp_path: Path,
) -> None:
    """recognize_item & ozon_poll_task -> queued; ozon_upload/ozon_restore/sync -> failed."""
    db_path = tmp_path / "recovery.db"
    engine, factory, _ = await init_sqlite_db(db_path)
    try:
        item_id, account_id = await seed_item_and_account(factory)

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
    engine, factory, _ = await init_sqlite_db(db_path)
    try:
        item_id, account_id = await seed_item_and_account(factory)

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
    engine, factory, _ = await init_sqlite_db(db_path)
    try:
        item_id, account_id = await seed_item_and_account(factory)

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


@pytest.mark.parametrize("limit", [1, 2])
async def test_worker_limits_recognition_without_blocking_ozon(db_env: DbEnv, limit: int) -> None:
    _, factory, _ = db_env
    async with factory.begin() as session:
        for _ in range(3):
            item = Item(category_code="BK")
            session.add(item)
            await session.flush()
            await enqueue_job(session, job_type="recognize_item", item_id=item.id)
        await enqueue_job(session, job_type="ozon_poll_task")

    recognition_jobs = []
    initial_batch_started = asyncio.Event()
    all_recognition_started = asyncio.Event()
    ozon_started = asyncio.Event()
    release = asyncio.Event()

    async def recognize(ctx: JobExecutionContext) -> None:
        recognition_jobs.append(ctx.job_id)
        if len(recognition_jobs) == limit:
            initial_batch_started.set()
        if len(recognition_jobs) == 3:
            all_recognition_started.set()
        await release.wait()

    async def poll_ozon(_: JobExecutionContext) -> None:
        ozon_started.set()

    worker = BackgroundWorker(
        factory,
        settings=Settings(_env_file=None, ai_max_concurrent_jobs=limit),
        handlers={"recognize_item": recognize, "ozon_poll_task": poll_ozon},
    )
    await worker.start()
    try:
        await asyncio.wait_for(initial_batch_started.wait(), timeout=3)
        await asyncio.wait_for(ozon_started.wait(), timeout=3)
        assert len(recognition_jobs) == limit
        release.set()
        await asyncio.wait_for(all_recognition_started.wait(), timeout=3)
    finally:
        release.set()
        await worker.stop()


async def test_worker_preserves_external_cancellation_during_execution(
    tmp_path: Path,
) -> None:
    """If a job is cancelled while running, worker finalization does not overwrite it with done."""
    db_path = tmp_path / "cancel_running.db"
    engine, factory, _ = await init_sqlite_db(db_path)
    try:
        item_id, account_id = await seed_item_and_account(factory)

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
# 2. FastAPI Lifespan + /api/backups + /api/jobs end-to-end integration
# ============================================================================


async def test_fastapi_lifespan_startup_backup_recovery_and_api_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    db_env: DbEnv,
) -> None:
    """FastAPI lifespan creates hot backup, recovers interrupted jobs, and serves /api/jobs + /api/backups."""
    engine, factory, db_path = db_env
    data_dir = db_path.parent
    db_url = str(engine.url)
    try:
        item_id, account_id = await seed_item_and_account(factory)

        # Pre-seed interrupted jobs before app startup
        async with factory() as session:
            rec_job = BackgroundJob(
                job_type="ozon_poll_task",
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
        app_pin=secrets.token_hex(16),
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

    # Freeze dispatch at the recovery/claim boundary so the queued cancellation can be tested
    # deterministically now that ozon_poll_task has a production handler.
    monkeypatch.setattr(BackgroundWorker, "_eligible_job_types", lambda self: [])
    with TestClient(app) as client:
        employee = client.get("/api/auth/employees").json()[0]
        assert client.post(
            "/api/auth/login",
            json={"pin": settings.app_pin, "user_id": employee["id"]},
        ).status_code == 200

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
        assert {"ozon_upload", "ozon_restore", "ozon_poll_task"} <= set(status_data["registered_handlers"])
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

