"""API endpoints for listing, creating, and downloading hot SQLite backups."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from backend.config import Settings, get_settings
from backend.db.session import init_app_db
from backend.services.backup import (
    BackupInfo,
    create_hot_backup,
    get_latest_backup,
    list_backups,
    resolve_backup_file,
)

router = APIRouter(prefix="/api/backups", tags=["backups"])


class BackupFileResponse(BaseModel):
    """Metadata of a single SQLite backup file."""

    filename: str
    backup_date: str
    size_bytes: int
    created_at: datetime


class BackupListResponse(BaseModel):
    """List of available backups and rotation settings."""

    items: list[BackupFileResponse]
    backups_dir: str
    keep_count: int


class BackupCreateResponse(BaseModel):
    """Result of an on-demand hot SQLite backup."""

    created: bool
    backup: BackupFileResponse | None = None
    deleted_old_files: list[str] = []
    skipped_reason: str | None = None


def _get_app_settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


def _get_backups_dir(request: Request) -> Path:
    return _get_app_settings(request).resolved_data_dir / "backups"


def _to_response(info: BackupInfo) -> BackupFileResponse:
    return BackupFileResponse(
        filename=info.filename,
        backup_date=info.backup_date,
        size_bytes=info.size_bytes,
        created_at=info.created_at,
    )


@router.get("", response_model=BackupListResponse)
async def list_backups_endpoint(request: Request) -> BackupListResponse:
    """List all available SQLite backups in `DATA_DIR/backups/` (newest first)."""
    settings = _get_app_settings(request)
    backups_dir = settings.resolved_data_dir / "backups"
    backups = list_backups(backups_dir)
    return BackupListResponse(
        items=[_to_response(item) for item in backups],
        backups_dir=backups_dir.as_posix(),
        keep_count=settings.backup_keep_count,
    )


@router.post("", response_model=BackupCreateResponse)
async def create_backup_endpoint(request: Request) -> BackupCreateResponse:
    """Trigger an immediate hot SQLite backup (`VACUUM INTO`) and rotation."""
    settings = _get_app_settings(request)
    engine: AsyncEngine | None = getattr(request.app.state, "db_engine", None)
    if engine is None:
        init_app_db(request.app, settings=settings)
        engine = request.app.state.db_engine

    result = await create_hot_backup(
        engine,
        settings.resolved_data_dir / "backups",
        keep_count=settings.backup_keep_count,
        timezone_name=settings.app_timezone,
    )
    return BackupCreateResponse(
        created=result.created,
        backup=_to_response(result.backup) if result.backup is not None else None,
        deleted_old_files=[p.name for p in result.deleted_files],
        skipped_reason=result.skipped_reason,
    )


@router.get("/latest/download")
async def download_latest_backup(request: Request) -> FileResponse:
    """Download the newest SQLite backup file."""
    backups_dir = _get_backups_dir(request)
    latest = get_latest_backup(backups_dir)
    if latest is None:
        raise HTTPException(status_code=404, detail="No backup files found")
    return FileResponse(
        latest.path,
        media_type="application/vnd.sqlite3",
        filename=latest.filename,
    )


@router.get("/{filename}/download")
async def download_backup_by_name(request: Request, filename: str) -> FileResponse:
    """Download a specific validated SQLite backup file by name."""
    backups_dir = _get_backups_dir(request)
    target = resolve_backup_file(backups_dir, filename)
    if target is None:
        raise HTTPException(status_code=404, detail="Backup file not found")
    return FileResponse(
        target,
        media_type="application/vnd.sqlite3",
        filename=target.name,
    )

