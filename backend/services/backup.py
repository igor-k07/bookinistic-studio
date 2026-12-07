"""Hot SQLite backup service (`VACUUM INTO`), Windows path normalization, and rotation.

Implements ARCHITECTURE.md §7 and AGENTS.md invariants #10, #11:
- Runs only for SQLite engines (graceful no-op on PostgreSQL).
- Uses `VACUUM INTO` into a temporary file, then atomically replaces
  `DATA_DIR/backups/app_YYYY-MM-DD.db`.
- Cleans up unfinished `.tmp` files before creating a new backup.
- Normalizes paths to POSIX forward slashes (`as_posix()`) for Windows compatibility.
- Rotates old backups keeping the newest `BACKUP_KEEP_COUNT` files.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.ext.asyncio import AsyncEngine

from backend.db.session import is_sqlite, sqlite_vacuum_into

logger = logging.getLogger(__name__)

BACKUP_FILENAME_RE = re.compile(r"^app_(\d{4}-\d{2}-\d{2})\.db$")
TEMP_BACKUP_GLOB = "app_*.db.tmp"
DEFAULT_BACKUP_INTERVAL = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class BackupInfo:
    """Metadata for a single SQLite backup file."""

    filename: str
    path: Path
    backup_date: str
    size_bytes: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class BackupResult:
    """Outcome of a backup creation or startup check."""

    created: bool
    backup: BackupInfo | None = None
    deleted_files: tuple[Path, ...] = field(default_factory=tuple)
    cleaned_temp_files: tuple[Path, ...] = field(default_factory=tuple)
    skipped_reason: str | None = None


def normalize_sqlite_backup_path(path: Path | str) -> str:
    """Normalize a local filesystem path to a SQLite `VACUUM INTO` literal string.

    Converts Windows backslashes (`\\`) to POSIX forward slashes (`/`) and escapes
    single quotes (`'` -> `''`) so `VACUUM INTO '...'` works identically on macOS
    and Windows (including paths with Cyrillic characters or spaces).
    """
    if isinstance(path, Path):
        posix_path = path.resolve().as_posix()
    else:
        posix_path = path.replace("\\", "/")
    return posix_path.replace("'", "''")


def _resolve_timezone(timezone_name: str) -> ZoneInfo | UTC.__class__:
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        logger.warning(
            "Unknown APP_TIMEZONE %r for backup naming; falling back to UTC",
            timezone_name,
        )
        return UTC


def _build_backup_info(path: Path, backup_date: str) -> BackupInfo:
    stat = path.stat()
    return BackupInfo(
        filename=path.name,
        path=path,
        backup_date=backup_date,
        size_bytes=stat.st_size,
        created_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
    )


def cleanup_temp_backups(backups_dir: Path) -> list[Path]:
    """Remove any unfinished `app_*.db.tmp` files left from interrupted backups."""
    if not backups_dir.is_dir():
        return []

    removed: list[Path] = []
    for candidate in sorted(backups_dir.glob(TEMP_BACKUP_GLOB)):
        if candidate.is_file():
            try:
                candidate.unlink()
                removed.append(candidate)
            except OSError as exc:
                logger.warning("Failed to remove stale temp backup %s: %s", candidate, exc)
    return removed


def list_backups(backups_dir: Path) -> list[BackupInfo]:
    """Return all valid `app_YYYY-MM-DD.db` backups sorted newest-first."""
    if not backups_dir.is_dir():
        return []

    backups: list[BackupInfo] = []
    for entry in backups_dir.iterdir():
        if not entry.is_file():
            continue
        match = BACKUP_FILENAME_RE.match(entry.name)
        if not match:
            continue
        backups.append(_build_backup_info(entry, match.group(1)))

    backups.sort(
        key=lambda item: (item.backup_date, item.created_at, item.filename),
        reverse=True,
    )
    return backups


def get_latest_backup(backups_dir: Path) -> BackupInfo | None:
    """Return the most recent valid backup file, or None if none exist."""
    backups = list_backups(backups_dir)
    return backups[0] if backups else None


def is_backup_due(
    backups_dir: Path,
    *,
    now: datetime | None = None,
    max_age: timedelta = DEFAULT_BACKUP_INTERVAL,
) -> bool:
    """Return True if no backups exist or the latest backup is older than `max_age`."""
    latest = get_latest_backup(backups_dir)
    if latest is None:
        return True

    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    return (now_utc - latest.created_at) > max_age


def rotate_backups(backups_dir: Path, keep_count: int) -> list[Path]:
    """Delete oldest backup files beyond `keep_count` (minimum 1 kept)."""
    effective_keep = max(int(keep_count), 1)
    backups = list_backups(backups_dir)
    if len(backups) <= effective_keep:
        return []

    deleted: list[Path] = []
    for old_backup in backups[effective_keep:]:
        try:
            old_backup.path.unlink()
            deleted.append(old_backup.path)
        except OSError as exc:
            logger.warning("Failed to delete old backup %s: %s", old_backup.path, exc)
    return deleted


def resolve_backup_file(backups_dir: Path, filename: str) -> Path | None:
    """Safely resolve a backup filename inside `backups_dir`, blocking traversal."""
    if not BACKUP_FILENAME_RE.match(filename):
        return None
    if not backups_dir.is_dir():
        return None

    root = backups_dir.resolve()
    candidate = (root / filename).resolve()
    if not candidate.is_relative_to(root):
        return None
    if not candidate.is_file():
        return None
    return candidate


async def create_hot_backup(
    engine: AsyncEngine,
    backups_dir: Path,
    *,
    keep_count: int = 14,
    timezone_name: str = "Europe/Moscow",
    now: datetime | None = None,
) -> BackupResult:
    """Create a hot SQLite backup via `VACUUM INTO` and rotate old copies.

    Returns a no-op `BackupResult(created=False, skipped_reason="non_sqlite")`
    when `engine` is not SQLite (e.g. PostgreSQL).
    """
    if not is_sqlite(engine):
        return BackupResult(created=False, skipped_reason="non_sqlite")

    backups_dir.mkdir(parents=True, exist_ok=True)
    cleaned_temps = tuple(cleanup_temp_backups(backups_dir))

    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    local_tz = _resolve_timezone(timezone_name)
    date_str = now_utc.astimezone(local_tz).strftime("%Y-%m-%d")

    final_path = backups_dir / f"app_{date_str}.db"
    tmp_path = backups_dir / f"app_{date_str}.db.tmp"

    try:
        executed = await sqlite_vacuum_into(engine, tmp_path)
        if not executed:
            return BackupResult(
                created=False,
                cleaned_temp_files=cleaned_temps,
                skipped_reason="non_sqlite",
            )
        tmp_path.replace(final_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    deleted_files = tuple(rotate_backups(backups_dir, keep_count))
    backup_info = _build_backup_info(final_path, date_str)
    logger.info(
        "Created hot SQLite backup %s (%d bytes); rotated %d old file(s)",
        final_path.as_posix(),
        backup_info.size_bytes,
        len(deleted_files),
    )
    return BackupResult(
        created=True,
        backup=backup_info,
        deleted_files=deleted_files,
        cleaned_temp_files=cleaned_temps,
    )


async def run_startup_backup_if_due(
    engine: AsyncEngine,
    backups_dir: Path,
    *,
    keep_count: int = 14,
    timezone_name: str = "Europe/Moscow",
    now: datetime | None = None,
    max_age: timedelta = DEFAULT_BACKUP_INTERVAL,
) -> BackupResult:
    """Run hot SQLite backup at server startup only if > 24h passed since last backup."""
    if not is_sqlite(engine):
        return BackupResult(created=False, skipped_reason="non_sqlite")

    cleaned_temps = tuple(cleanup_temp_backups(backups_dir))
    if not is_backup_due(backups_dir, now=now, max_age=max_age):
        latest = get_latest_backup(backups_dir)
        return BackupResult(
            created=False,
            backup=latest,
            cleaned_temp_files=cleaned_temps,
            skipped_reason="recent_backup_exists",
        )

    result = await create_hot_backup(
        engine,
        backups_dir,
        keep_count=keep_count,
        timezone_name=timezone_name,
        now=now,
    )
    return BackupResult(
        created=result.created,
        backup=result.backup,
        deleted_files=result.deleted_files,
        cleaned_temp_files=cleaned_temps + result.cleaned_temp_files,
        skipped_reason=result.skipped_reason,
    )

