"""Shared pytest fixtures for backend test suites."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic import command

from backend.db import create_db_engine, create_session_factory
from backend.tests.factories import DbEnv, make_alembic_config


@pytest.fixture()
async def db_env(tmp_path: Path) -> AsyncIterator[DbEnv]:
    """Provision an isolated Alembic-migrated file-backed SQLite WAL database."""
    db_file = tmp_path / "test_db" / "app.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    command.upgrade(make_alembic_config(db_url), "head")

    engine = create_db_engine(db_url)
    factory = create_session_factory(engine)
    try:
        yield engine, factory, db_file
    finally:
        await engine.dispose()

