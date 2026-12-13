"""Hot SQLite backup service (`VACUUM INTO`), Windows path normalization, and rotation.

Implements ARCHITECTURE.md §7 and AGENTS.md invariants #10, #11:
- Runs only for SQLite engines (graceful no-op on PostgreSQL).
- Uses `VACUUM INTO` into a temporary file, then atomically replaces
  `DATA_DIR/backups/app_YYYY-MM-DD.db`.
- Cleans up unfinished `.tmp` files before creating a new backup.
- Normalizes paths to POSIX forward slashes (`as_posix()`) for Windows compatibility.
- Rotates old backups keeping the newest `BACKUP_KEEP_COUNT` files.
- Keeps pre-migration snapshots in separate files outside daily rotation.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.ext.asyncio import AsyncEngine

from backend.db.session import is_sqlite, sqlite_vacuum_into

logger = logging.getLogger(__name__)

BACKUP_FILENAME_RE = re.compile(r"^app_(\d{4}-\d{2}-\d{2})\.db$")
TEMP_BACKUP_GLOB = "app_*.db.tmp"
DEFAULT_BACKUP_INTERVAL = timedelta(hours=24)
DEFAULT_BACKUP_CHECK_INTERVAL_SECONDS = 3600.0

_LOOP_BACKUP_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Path, asyncio.Lock]] = (
    WeakKeyDictionary()
)


def _get_backup_lock(backups_dir: Path) -> asyncio.Lock:
    """Return a per-event-loop lock serializing backups for `backups_dir`."""
    loop = asyncio.get_running_loop()
    locks = _LOOP_BACKUP_LOCKS.setdefault(loop, {})
    key = backups_dir.resolve()
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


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
    """Return True if no backups exist or at least `max_age` elapsed since the latest backup."""
    latest = get_latest_backup(backups_dir)
    if latest is None:
        return True

    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    return (now_utc - latest.created_at) >= max_age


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


async def _write_sqlite_backup(engine: AsyncEngine, final_path: Path) -> bool:
    tmp_path = final_path.with_name(f"{final_path.stem}.{uuid4().hex}.db.tmp")
    try:
        executed = await sqlite_vacuum_into(engine, tmp_path)
        if executed:
            tmp_path.replace(final_path)
        return executed
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove temp backup %s: %s", tmp_path, exc)


async def _create_hot_backup_unlocked(
    engine: AsyncEngine,
    backups_dir: Path,
    *,
    keep_count: int = 14,
    timezone_name: str = "Europe/Moscow",
    now: datetime | None = None,
) -> BackupResult:
    """Internal hot backup implementation; caller must hold `_get_backup_lock(backups_dir)`."""
    backups_dir.mkdir(parents=True, exist_ok=True)
    cleaned_temps = tuple(cleanup_temp_backups(backups_dir))

    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    local_tz = _resolve_timezone(timezone_name)
    date_str = now_utc.astimezone(local_tz).strftime("%Y-%m-%d")

    final_path = backups_dir / f"app_{date_str}.db"
    if not await _write_sqlite_backup(engine, final_path):
        return BackupResult(
            created=False,
            cleaned_temp_files=cleaned_temps,
            skipped_reason="non_sqlite",
        )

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


async def create_pre_migration_backup(engine: AsyncEngine, backups_dir: Path) -> Path:
    """Keep a standalone SQLite snapshot for this migration attempt."""
    backups_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H%M%SZ")
    path = backups_dir / f"app_{timestamp}_{uuid4().hex}.db"
    if not await _write_sqlite_backup(engine, path):
        raise ValueError("Pre-migration backups require a SQLite engine")
    return path


async def create_hot_backup(
    engine: AsyncEngine,
    backups_dir: Path,
    *,
    keep_count: int = 14,
    timezone_name: str = "Europe/Moscow",
    now: datetime | None = None,
) -> BackupResult:
    """Create a hot SQLite backup via `VACUUM INTO` and rotate old copies.

    Serialized per `backups_dir` so concurrent manual and scheduled backups never
    clobber each other's temporary files. Returns a no-op
    `BackupResult(created=False, skipped_reason="non_sqlite")` when `engine` is
    not SQLite (e.g. PostgreSQL).
    """
    if not is_sqlite(engine):
        return BackupResult(created=False, skipped_reason="non_sqlite")

    async with _get_backup_lock(backups_dir):
        return await _create_hot_backup_unlocked(
            engine,
            backups_dir,
            keep_count=keep_count,
            timezone_name=timezone_name,
            now=now,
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
    """Run hot SQLite backup only if at least `max_age` (24h) passed since last backup."""
    if not is_sqlite(engine):
        return BackupResult(created=False, skipped_reason="non_sqlite")

    async with _get_backup_lock(backups_dir):
        cleaned_temps = tuple(cleanup_temp_backups(backups_dir))
        if not is_backup_due(backups_dir, now=now, max_age=max_age):
            latest = get_latest_backup(backups_dir)
            return BackupResult(
                created=False,
                backup=latest,
                cleaned_temp_files=cleaned_temps,
                skipped_reason="recent_backup_exists",
            )

        result = await _create_hot_backup_unlocked(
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


class BackupScheduler:
    """Periodic background checker ensuring daily SQLite backups on long-running servers."""

    def __init__(
        self,
        engine: AsyncEngine,
        backups_dir: Path,
        *,
        keep_count: int = 14,
        timezone_name: str = "Europe/Moscow",
        check_interval_seconds: float = DEFAULT_BACKUP_CHECK_INTERVAL_SECONDS,
        max_age: timedelta = DEFAULT_BACKUP_INTERVAL,
        now_provider: Callable[[], datetime] | None = None,
        on_result: Callable[[BackupResult], None] | None = None,
    ) -> None:
        self._engine = engine
        self._backups_dir = backups_dir
        self._keep_count = keep_count
        self._timezone_name = timezone_name
        self._check_interval_seconds = max(0.01, check_interval_seconds)
        self._max_age = max_age
        self._now_provider = now_provider
        self._on_result = on_result
        self._stop_event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the periodic backup check task (no-op on non-SQLite engines)."""
        if self.is_running or not is_sqlite(self._engine):
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(
            self._run_loop(),
            name="sqlite-daily-backup-scheduler",
        )

    async def stop(self) -> None:
        """Stop the periodic backup check task cleanly."""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            finally:
                self._task = None
                self._stop_event = None

    def _compute_wait_seconds(self) -> float:
        """Sleep up to `check_interval_seconds`, waking right at the 24h due boundary."""
        latest = get_latest_backup(self._backups_dir)
        if latest is None:
            return self._check_interval_seconds
        now_utc = (
            self._now_provider().astimezone(UTC)
            if self._now_provider is not None
            else datetime.now(UTC)
        )
        remaining = (latest.created_at + self._max_age - now_utc).total_seconds()
        if remaining <= 0:
            return self._check_interval_seconds
        return max(0.01, min(self._check_interval_seconds, remaining))

    async def _run_loop(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            wait_seconds = self._compute_wait_seconds()
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=wait_seconds,
                )
                break
            except TimeoutError:
                pass

            if self._stop_event.is_set():
                break

            try:
                current_now = self._now_provider() if self._now_provider else None
                result = await run_startup_backup_if_due(
                    self._engine,
                    self._backups_dir,
                    keep_count=self._keep_count,
                    timezone_name=self._timezone_name,
                    now=current_now,
                    max_age=self._max_age,
                )
                if self._on_result is not None and result.created:
                    self._on_result(result)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Periodic SQLite backup check failed")


