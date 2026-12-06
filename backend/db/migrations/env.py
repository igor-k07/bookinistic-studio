"""Alembic migration environment supporting async SQLite (aiosqlite) and PostgreSQL (asyncpg)."""

from __future__ import annotations

import asyncio
import concurrent.futures
from collections.abc import Coroutine
from logging.config import fileConfig
from pathlib import Path
from typing import Any

from alembic import context
from sqlalchemy import create_engine, event, pool
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import async_engine_from_config

from backend.config import PROJECT_ROOT, get_settings
from backend.db.models import Base

config = context.config

if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _resolve_database_url() -> str:
    """Return explicit sqlalchemy.url override if set, else Settings().database_url."""
    configured = (config.get_main_option("sqlalchemy.url") or "").strip()
    if configured:
        return configured
    return get_settings().database_url


def _ensure_sqlite_parent_dir(db_url: str) -> None:
    """Create parent directory for file-backed SQLite DBs so clean checkouts migrate smoothly."""
    url = make_url(db_url)
    if not url.drivername.startswith("sqlite"):
        return
    database = url.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return

    db_path = Path(database)
    if not db_path.is_absolute():
        db_path = (PROJECT_ROOT / db_path).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)


def _enable_sqlite_foreign_keys(dbapi_connection: Any, _connection_record: Any) -> None:
    """Ensure SQLite enforces foreign keys during migrations."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def do_run_migrations(connection: Connection) -> None:
    """Configure Alembic context and execute migrations on a synchronous Connection."""
    is_sqlite = connection.dialect.name == "sqlite"
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        render_as_batch=is_sqlite,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations(db_url: str) -> None:
    """Run migrations against an async SQLAlchemy engine (aiosqlite / asyncpg)."""
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = db_url

    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    if connectable.dialect.name == "sqlite":
        event.listen(connectable.sync_engine, "connect", _enable_sqlite_foreign_keys)

    try:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


def _run_coro_sync(coro: Coroutine[Any, Any, None]) -> None:
    """Execute async migration coroutine safely both in CLI and inside running event loops."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(coro)
        return

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(asyncio.run, coro).result()


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode (SQL script emission without DB connection)."""
    url = _resolve_database_url()
    is_sqlite = make_url(url).drivername.startswith("sqlite")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        render_as_batch=is_sqlite,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    provided_connection: Connection | None = config.attributes.get("connection")
    if provided_connection is not None:
        do_run_migrations(provided_connection)
        return

    db_url = _resolve_database_url()
    _ensure_sqlite_parent_dir(db_url)
    parsed = make_url(db_url)

    # Async drivers (sqlite+aiosqlite, postgresql+asyncpg)
    if "+" in parsed.drivername and any(
        async_drv in parsed.drivername for async_drv in ("aiosqlite", "asyncpg", "aiopg")
    ):
        _run_coro_sync(run_async_migrations(db_url))
        return

    # Fallback for synchronous URLs (e.g. sqlite:///... or postgresql+psycopg://...)
    connectable = create_engine(db_url, poolclass=pool.NullPool)
    if connectable.dialect.name == "sqlite":
        event.listen(connectable, "connect", _enable_sqlite_foreign_keys)

    try:
        with connectable.connect() as connection:
            do_run_migrations(connection)
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

