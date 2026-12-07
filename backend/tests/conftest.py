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
    """Provision a migrated SQLite WAL database for tests with their own catalog data."""
    db_file = tmp_path / "test_db" / "app.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    # These tests install their own accounts, categories and attribute fixtures.
    command.upgrade(make_alembic_config(db_url), "0003_seed_initial_admin")

    engine = create_db_engine(db_url)
    factory = create_session_factory(engine)
    try:
        yield engine, factory, db_file
    finally:
        await engine.dispose()

