"""Process-local monitoring of the keys loaded by Studio."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.config import Settings
from backend.db.models import OzonAccount
from backend.services.ozon_client import OzonClient, OzonCredentialsError, OzonError, OzonHTTPError

ConnectionStatus = Literal[
    "pending", "not_configured", "connected", "insufficient_permissions", "rejected", "unavailable",
]
ExpiryStatus = Literal["unknown", "valid", "expiring", "urgent", "expired"]
DAILY_SECONDS = 24 * 60 * 60
RETRY_SECONDS = 60 * 60
SCAN_SECONDS = 60
logger = logging.getLogger(__name__)


def expiry_status(expires_at: datetime | None, now: datetime) -> ExpiryStatus:
    if expires_at is None:
        return "unknown"
    remaining = expires_at - now
    if remaining <= timedelta(0):
        return "expired"
    if remaining <= timedelta(days=3):
        return "urgent"
    if remaining <= timedelta(days=14):
        return "expiring"
    return "valid"


class KeyStatus(BaseModel):
    connection: ConnectionStatus = "pending"
    expiry: ExpiryStatus = "unknown"
    expires_at: datetime | None = None
    checked_at: datetime | None = None


class OzonKeyMonitor:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        self._sessions = sessions
        self._settings = settings
        self._results: dict[int, KeyStatus] = {}
        self._due: dict[int, float] = {}
        self._checks: dict[int, asyncio.Task[None]] = {}
        self._loop: asyncio.Task[None] | None = None

    def status(self, account_id: int) -> KeyStatus:
        result = self._results.get(account_id, KeyStatus())
        return result.model_copy(update={"expiry": expiry_status(result.expires_at, datetime.now(UTC))})

    def start(self) -> None:
        self._loop = asyncio.create_task(self._run())

    async def stop(self) -> None:
        tasks = list(self._checks.values())
        if self._loop:
            tasks.append(self._loop)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def check(self, account: OzonAccount) -> KeyStatus:
        # Automatic checks and repeated clicks share the in-flight request.
        task = self._checks.get(account.id)
        if task is None:
            task = asyncio.create_task(self._refresh(account))
            self._checks[account.id] = task
        await asyncio.shield(task)
        return self.status(account.id)

    async def _refresh(self, account: OzonAccount) -> None:
        connection: ConnectionStatus
        expires_at = self.status(account.id).expires_at
        try:
            try:
                async with OzonClient.for_account(account, self._settings) as client:
                    access = await client.key_access()
            except OzonCredentialsError:
                connection = "not_configured"
            except OzonError as exc:
                rejected = isinstance(exc, OzonHTTPError) and exc.status_code in {400, 401, 403}
                connection = "rejected" if rejected else "unavailable"
            else:
                expires_at = access.expires_at
                connection = "connected" if access.supports_studio else "insufficient_permissions"

            self._results[account.id] = KeyStatus(
                connection=connection, expires_at=expires_at, checked_at=datetime.now(UTC),
            )
            delay = RETRY_SECONDS if connection == "unavailable" else DAILY_SECONDS
            self._due[account.id] = monotonic() + delay
        finally:
            self._checks.pop(account.id, None)

    async def _check_due(self) -> None:
        async with self._sessions() as session:
            accounts = list(await session.scalars(select(OzonAccount)))
        now = monotonic()
        await asyncio.gather(*(self.check(account) for account in accounts if self._due.get(account.id, 0) <= now))

    async def _run(self) -> None:
        while True:
            try:
                await self._check_due()
            except SQLAlchemyError:
                logger.warning("Не удалось получить список кабинетов для проверки ключей Ozon")
            await asyncio.sleep(SCAN_SECONDS)
