"""Alembic migration environment supporting async SQLite (aiosqlite) and PostgreSQL (asyncpg)."""

from __future__ import annotations

import asyncio
import concurrent.futures
from collections.abc import Coroutine
from logging.config import fileConfig
from typing import Any

from alembic import context
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import async_engine_from_config

from backend.config import get_settings
from backend.db.models import Base
from backend.db.session import (
    configure_sqlite_pragmas,
    ensure_sqlite_parent_dir,
    include_alembic_name,
)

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


def do_run_migrations(connection: Connection) -> None:
    """Configure Alembic context and execute migrations on a synchronous Connection."""
    is_sqlite = connection.dialect.name == "sqlite"
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_name=include_alembic_name,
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
    configure_sqlite_pragmas(connectable)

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
        include_name=include_alembic_name,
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
    ensure_sqlite_parent_dir(db_url)
    parsed = make_url(db_url)

    # Async drivers (sqlite+aiosqlite, postgresql+asyncpg)
    if "+" in parsed.drivername and any(
        async_drv in parsed.drivername for async_drv in ("aiosqlite", "asyncpg", "aiopg")
    ):
        _run_coro_sync(run_async_migrations(db_url))
        return

    # Fallback for synchronous URLs (e.g. sqlite:///... or postgresql+psycopg://...)
    connectable = create_engine(db_url, poolclass=pool.NullPool)
    configure_sqlite_pragmas(connectable)

    try:
        with connectable.connect() as connection:
            do_run_migrations(connection)
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
