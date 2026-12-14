"""FastAPI entry point and strict SPA static file serving."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.routing import Match
from starlette.types import Scope

from backend.api import auth_router, backups_router, jobs_router, users_router
from backend.api.auth import require_same_origin, require_user
from backend.api.catalog import router as catalog_router
from backend.api.dictionaries import router as dictionaries_router
from backend.api.items import router as items_router
from backend.api.lan import router as lan_router
from backend.api.uploads import router as uploads_router
from backend.services.worker.publication import PUBLICATION_HANDLERS
from backend.api.photos import router as photos_router
from backend.api.settings import router as settings_router
from backend.config import DEFAULT_FRONTEND_DIST_DIR, Settings, get_settings
from backend.db.session import dispose_app_db, init_app_db
from backend.heavy_cpu import get_heavy_cpu_semaphore
from backend.services.auth import load_signing_key
from backend.services.backup import (
    DEFAULT_BACKUP_CHECK_INTERVAL_SECONDS,
    BackupResult,
    BackupScheduler,
    run_startup_backup_if_due,
)
from backend.services.media import recover_staged_uploads
from backend.services.ozon_sync import sync_catalog
from backend.services.ozon_key_status import OzonKeyMonitor
from backend.services.recognition import recognize_item
from backend.services.worker import (
    BackgroundWorker,
    JobHandler,
    OzonRecoveryReconciler,
)

APP_NAME = "bookinistic-studio"
APP_VERSION = "0.1.0"

INDEX_CACHE_CONTROL = "no-cache, no-store, must-revalidate"
ASSETS_CACHE_CONTROL = "public, max-age=31536000, immutable"
RESERVED_PREFIXES = ("api", "media")


class HealthResponse(BaseModel):
    """Health check response payload."""

    status: Literal["ok"] = "ok"
    app: str = APP_NAME
    version: str = APP_VERSION
    timezone: str
    frontend_built: bool


def _is_reserved_path(full_path: str) -> bool:
    """Return True if path belongs to /api/* or /media/*."""
    normalized = full_path.lstrip("/")
    for prefix in RESERVED_PREFIXES:
        if normalized == prefix or normalized.startswith(f"{prefix}/"):
            return True
    return False


class _SpaFallbackRoute(APIRoute):
    """Catch-all SPA route that never matches reserved /api/* or /media/* paths.

    Excluding reserved prefixes at match time guarantees that unknown /api/* and
    /media/* routes return 404 Not Found for every HTTP method (including POST,
    PATCH, DELETE) rather than 405 Method Not Allowed, while existing endpoints
    still return 405 on unsupported methods.
    """

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if scope["type"] == "http" and _is_reserved_path(scope.get("path", "")):
            return Match.NONE, {}
        return super().matches(scope)


def _is_assets_path(full_path: str) -> bool:
    """Return True if path belongs to /assets/*."""
    normalized = full_path.lstrip("/")
    return normalized == "assets" or normalized.startswith("assets/")


def _safe_resolve_dist_file(dist_root: Path, full_path: str) -> Path | None:
    """Resolve a path inside dist_root, rejecting traversal attempts.

    Returns None when the path contains invalid characters, traversal segments,
    or resolves outside dist_root (including via symlinks).
    """
    if "\x00" in full_path or "\\" in full_path:
        return None

    rel = full_path.lstrip("/")
    if not rel:
        return dist_root / "index.html"

    parts = Path(rel).parts
    if any(part == ".." for part in parts):
        return None

    candidate = (dist_root / rel).resolve()
    if not candidate.is_relative_to(dist_root):
        return None

    return candidate


def create_app(
    *,
    settings: Settings | None = None,
    frontend_dist_dir: Path | None = None,
    job_handlers: Mapping[str, JobHandler] | None = None,
    job_reconciler: OzonRecoveryReconciler | None = None,
    worker_poll_interval_seconds: float = 0.5,
    backup_check_interval_seconds: float = DEFAULT_BACKUP_CHECK_INTERVAL_SECONDS,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    app_settings = settings or get_settings()
    dist_dir = (frontend_dist_dir or DEFAULT_FRONTEND_DIST_DIR).resolve()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        get_heavy_cpu_semaphore(app_settings.media_max_concurrent_jobs)
        application.state.signing_key = await asyncio.to_thread(load_signing_key, app_settings)
        session_factory = init_app_db(application, settings=app_settings)
        await recover_staged_uploads(session_factory, app_settings.resolved_data_dir)
        engine = application.state.db_engine
        backups_dir = app_settings.resolved_data_dir / "backups"

        backup_result = await run_startup_backup_if_due(
            engine,
            backups_dir,
            keep_count=app_settings.backup_keep_count,
            timezone_name=app_settings.app_timezone,
        )
        application.state.last_startup_backup = backup_result

        def _on_periodic_backup(result: BackupResult) -> None:
            application.state.last_startup_backup = result

        backup_scheduler = BackupScheduler(
            engine,
            backups_dir,
            keep_count=app_settings.backup_keep_count,
            timezone_name=app_settings.app_timezone,
            check_interval_seconds=backup_check_interval_seconds,
            on_result=_on_periodic_backup,
        )
        backup_scheduler.start()
        application.state.backup_scheduler = backup_scheduler

        worker = BackgroundWorker(
            session_factory,
            settings=app_settings,
            handlers={"recognize_item": recognize_item, "ozon_catalog_sync": sync_catalog,
                      **PUBLICATION_HANDLERS, **(job_handlers or {})},
            reconciler=job_reconciler,
            poll_interval_seconds=worker_poll_interval_seconds,
        )
        application.state.worker = worker
        application.state.last_recovery_report = await worker.start()

        key_monitor = OzonKeyMonitor(session_factory, app_settings)
        application.state.ozon_key_monitor = key_monitor
        key_monitor.start()
        try:
            yield
        finally:
            await key_monitor.stop()
            await backup_scheduler.stop()
            await worker.stop()
            await dispose_app_db(application)

    application = FastAPI(
        title="Букинистика / Ozon Studio",
        version=APP_VERSION,
        description="Локальный ассистент оцифровки и выгрузки букинистики на Ozon",
        lifespan=lifespan,
    )
    application.state.settings = app_settings
    application.state.frontend_dist_dir = dist_dir

    @application.get("/api/health", response_model=HealthResponse, tags=["system"])
    async def health_check() -> HealthResponse:
        index_path = dist_dir / "index.html"
        return HealthResponse(
            status="ok",
            app=APP_NAME,
            version=APP_VERSION,
            timezone=app_settings.app_timezone,
            frontend_built=index_path.is_file(),
        )

    application.include_router(auth_router)
    application.include_router(lan_router)
    application.include_router(users_router)
    application.include_router(settings_router)
    protected = [Depends(require_user), Depends(require_same_origin)]
    application.include_router(jobs_router, dependencies=protected)
    application.include_router(backups_router, dependencies=protected)
    application.include_router(dictionaries_router, dependencies=protected)
    application.include_router(items_router, dependencies=protected)
    application.include_router(uploads_router, dependencies=protected)
    application.include_router(catalog_router, dependencies=protected)
    application.include_router(photos_router, dependencies=protected)

    spa_router = APIRouter(route_class=_SpaFallbackRoute)

    @spa_router.api_route(
        "/{full_path:path}",
        methods=["GET", "HEAD"],
        include_in_schema=False,
    )
    async def serve_spa(full_path: str) -> FileResponse:
        if _is_reserved_path(full_path):
            raise HTTPException(status_code=404, detail="Not Found")

        index_file = (dist_dir / "index.html").resolve()
        if not index_file.is_relative_to(dist_dir) or not index_file.is_file():
            raise HTTPException(
                status_code=404,
                detail="Frontend build not found. Run 'cd frontend && npm run build'.",
            )

        candidate = _safe_resolve_dist_file(dist_dir, full_path)
        if candidate is None:
            raise HTTPException(status_code=404, detail="Not Found")

        if candidate == index_file:
            return FileResponse(
                index_file,
                headers={"Cache-Control": INDEX_CACHE_CONTROL},
            )

        if candidate.is_file():
            headers: dict[str, str] = {}
            if _is_assets_path(full_path):
                headers["Cache-Control"] = ASSETS_CACHE_CONTROL
            return FileResponse(candidate, headers=headers)

        if _is_assets_path(full_path):
            raise HTTPException(status_code=404, detail="Not Found")

        return FileResponse(
            index_file,
            headers={"Cache-Control": INDEX_CACHE_CONTROL},
        )

    application.include_router(spa_router)

    return application


app = create_app()

