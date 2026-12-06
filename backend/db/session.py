"""Async SQLAlchemy engine, SQLite PRAGMA hooks, session factory, and dialect helpers.

Implements ARCHITECTURE.md §3.1 and AGENTS.md invariants #3, #10, #11:
- Every SQLite connection enforces:
    * PRAGMA journal_mode=WAL
    * PRAGMA busy_timeout=5000
    * PRAGMA foreign_keys=ON
- Dialect-specific SQL (`BEGIN IMMEDIATE`, `SELECT ... FOR UPDATE`, `VACUUM INTO`)
  is strictly isolated behind engine/session dialect checks so business services stay
  100% portable between SQLite (`aiosqlite`) and PostgreSQL (`asyncpg`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, MutableMapping
from pathlib import Path
from typing import Any, TypeVar

from fastapi import FastAPI, Request
from sqlalchemy import Connection, Engine, Result, Select, event
from sqlalchemy.engine import Dialect, make_url
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from backend.config import PROJECT_ROOT, Settings, get_settings

SQLITE_BUSY_TIMEOUT_MS = 5000
SQLITE_BUSY_TIMEOUT_SECONDS = SQLITE_BUSY_TIMEOUT_MS / 1000.0

_TP = TypeVar("_TP", bound=tuple[Any, ...])

DialectTarget = (
    AsyncSession | AsyncConnection | AsyncEngine | Connection | Engine | Dialect | str
)


def get_dialect_name(target: DialectTarget) -> str:
    """Return normalized SQLAlchemy dialect name ('sqlite', 'postgresql', etc.)."""
    if isinstance(target, str):
        if "://" in target:
            return make_url(target).get_backend_name()
        return target.lower()
    if isinstance(target, Dialect):
        return target.name
    if isinstance(target, AsyncSession):
        bind = target.get_bind()
        return bind.dialect.name
    return target.dialect.name


def is_sqlite(target: DialectTarget) -> bool:
    """Return True when target runs on SQLite."""
    return get_dialect_name(target) == "sqlite"


def is_postgresql(target: DialectTarget) -> bool:
    """Return True when target runs on PostgreSQL."""
    return get_dialect_name(target) == "postgresql"


def is_sqlite_fts_shadow_or_table(name: str | None) -> bool:
    """Return True if table name belongs to the SQLite FTS5 `items_fts` virtual table."""
    if not name:
        return False
    return name == "items_fts" or name.startswith("items_fts_")


def include_alembic_name(
    name: str | None,
    type_: str,
    _parent_names: MutableMapping[str, str | None],
) -> bool:
    """Exclude SQLite FTS5 virtual/shadow tables and PG FTS expression index from autogenerate."""
    if type_ == "table" and is_sqlite_fts_shadow_or_table(name):
        return False
    if type_ == "index" and name == "ix_items_search_text_fts":
        return False
    return True


def ensure_sqlite_parent_dir(database_url: str) -> Path | None:
    """Ensure parent directory exists for a file-backed SQLite URL (macOS + Windows).

    Returns the resolved SQLite database file Path, or None for non-SQLite / `:memory:` URLs.
    """
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        return None

    database = url.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return None

    db_path = Path(database)
    if not db_path.is_absolute():
        db_path = (PROJECT_ROOT / db_path).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return db_path


def _apply_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
    """Execute mandatory SQLite PRAGMAs on every newly opened DBAPI connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS};")
        cursor.execute("PRAGMA foreign_keys=ON;")
    finally:
        cursor.close()


def configure_sqlite_pragmas(engine: AsyncEngine | Engine) -> None:
    """Attach SQLite PRAGMA listener (`WAL`, `busy_timeout=5000`, `foreign_keys=ON`)."""
    sync_engine = engine.sync_engine if isinstance(engine, AsyncEngine) else engine
    if sync_engine.dialect.name != "sqlite":
        return
    if not event.contains(sync_engine, "connect", _apply_sqlite_pragmas):
        event.listen(sync_engine, "connect", _apply_sqlite_pragmas)


def create_db_engine(
    database_url: str | None = None,
    *,
    echo: bool = False,
) -> AsyncEngine:
    """Create configured AsyncEngine for SQLite (`aiosqlite`) or PostgreSQL (`asyncpg`)."""
    resolved_url = (database_url or get_settings().database_url).strip()
    ensure_sqlite_parent_dir(resolved_url)

    connect_args: dict[str, Any] = {}
    if is_sqlite(resolved_url):
        connect_args["timeout"] = SQLITE_BUSY_TIMEOUT_SECONDS

    engine = create_async_engine(
        resolved_url,
        echo=echo,
        pool_pre_ping=True,
        connect_args=connect_args,
    )
    configure_sqlite_pragmas(engine)
    return engine


def create_session_factory(
    engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    """Create standard async_sessionmaker with `expire_on_commit=False`."""
    return async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


async def begin_immediate_if_sqlite(
    target: AsyncSession | AsyncConnection,
) -> None:
    """Acquire an IMMEDIATE write lock on SQLite; no-op on PostgreSQL.

    Why this matters on SQLite WAL:
    Starting a write unit-of-work with `BEGIN IMMEDIATE` BEFORE executing `SELECT`
    causes SQLite to wait up to `busy_timeout=5000` ms for any concurrent writer
    and then read the freshest committed snapshot, completely avoiding instant
    `SQLITE_BUSY_SNAPSHOT` errors on read-to-write upgrades.
    If the underlying SQLite driver connection is already inside a write transaction,
    this helper is an idempotent no-op.
    """
    if not is_sqlite(target):
        return

    conn = await target.connection() if isinstance(target, AsyncSession) else target
    raw_fairy = await conn.get_raw_connection()
    driver_conn = raw_fairy.driver_connection
    if driver_conn is not None and bool(getattr(driver_conn, "in_transaction", False)):
        return

    await conn.exec_driver_sql("BEGIN IMMEDIATE")


def for_update_if_supported(
    stmt: Select[_TP],
    target: DialectTarget,
    *,
    nowait: bool = False,
    skip_locked: bool = False,
) -> Select[_TP]:
    """Attach `FOR UPDATE` row lock on PostgreSQL; keep statement unchanged on SQLite."""
    if is_postgresql(target):
        return stmt.with_for_update(nowait=nowait, skip_locked=skip_locked)
    return stmt


async def lock_for_write(
    session: AsyncSession,
    stmt: Select[_TP],
    *,
    nowait: bool = False,
    skip_locked: bool = False,
) -> Result[_TP]:
    """Acquire dialect-appropriate write lock (`BEGIN IMMEDIATE` on SQLite / `FOR UPDATE` on PG) and execute `stmt`."""
    await begin_immediate_if_sqlite(session)
    locked_stmt = for_update_if_supported(
        stmt,
        session,
        nowait=nowait,
        skip_locked=skip_locked,
    )
    return await session.execute(locked_stmt)


async def sqlite_vacuum_into(
    engine: AsyncEngine,
    backup_path: Path,
) -> bool:
    """Create a hot consistent SQLite backup via `VACUUM INTO` (no-op returning False on PostgreSQL).

    Normalizes paths to POSIX forward slashes (`as_posix()`) for Windows compatibility
    and executes in AUTOCOMMIT mode outside any open transaction.
    """
    if not is_sqlite(engine):
        return False

    resolved_target = backup_path.resolve()
    resolved_target.parent.mkdir(parents=True, exist_ok=True)
    if resolved_target.exists():
        resolved_target.unlink()

    posix_target = resolved_target.as_posix().replace("'", "''")
    async with engine.connect() as conn:
        autocommit_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await autocommit_conn.exec_driver_sql(f"VACUUM INTO '{posix_target}'")
    return True


def init_app_db(
    app: FastAPI,
    *,
    settings: Settings | None = None,
    database_url: str | None = None,
) -> async_sessionmaker[AsyncSession]:
    """Initialize `db_engine` and `session_factory` on `app.state`."""
    app_settings = settings or getattr(app.state, "settings", None) or get_settings()
    target_url = database_url or app_settings.database_url
    engine = create_db_engine(target_url)
    factory = create_session_factory(engine)
    app.state.db_engine = engine
    app.state.session_factory = factory
    return factory


async def dispose_app_db(app: FastAPI) -> None:
    """Dispose `app.state.db_engine` cleanly during shutdown."""
    engine: AsyncEngine | None = getattr(app.state, "db_engine", None)
    if engine is not None:
        await engine.dispose()


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a short-lived `AsyncSession`."""
    factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state,
        "session_factory",
        None,
    )
    if factory is None:
        factory = init_app_db(request.app)

    async with factory() as session:
        yield session
