"""Key expiry, polling, and authorization against the isolated Studio API."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from backend.config import Settings
from backend.db.models import OzonAccount
from backend.services import ozon_key_status
from backend.services.ozon_client import BARCODE_GENERATE_PATH, STUDIO_METHODS, OzonClient
from backend.services.ozon_key_status import OzonKeyMonitor, expiry_status
from backend.tests.test_auth import client, login, settings

URL = "/api/settings"
NOW = datetime(2026, 12, 15, tzinfo=UTC)


@pytest.mark.parametrize(("offset", "expected"), [
    (None, "unknown"),
    (timedelta(seconds=-1), "expired"),
    (timedelta(0), "expired"),
    (timedelta(seconds=1), "urgent"),
    (timedelta(days=3), "urgent"),
    (timedelta(days=3, seconds=1), "expiring"),
    (timedelta(days=14), "expiring"),
    (timedelta(days=14, seconds=1), "valid"),
])
def test_expiry_thresholds(offset, expected):
    assert expiry_status(None if offset is None else NOW + offset, NOW) == expected


@pytest.mark.parametrize(("raw_expiry", "expected"), [
    ("2026-12-15T03:00:00+03:00", NOW),
    (None, None),
    ("not-a-date", None),
    ("2026-12-15T03:00:00", None),
])
async def test_roles_use_all_grants_and_normalize_expiry(raw_expiry, expected):
    def transport(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/roles"
        return httpx.Response(200, json={"expires_at": raw_expiry, "roles": [
            {"name": "Product", "methods": sorted(STUDIO_METHODS)},
            {"name": "Description Category", "methods": []},
            {"name": "Barcode", "methods": [BARCODE_GENERATE_PATH]},
        ]})

    async with httpx.AsyncClient(base_url="https://ozon.invalid", transport=httpx.MockTransport(transport)) as http:
        access = await OzonClient(http).key_access()
    assert access.expires_at == expected
    assert access.supports_studio and access.supports_barcode and access.has_studio_roles


async def test_automatic_and_manual_checks_share_a_request_and_retry_after_failure(monkeypatch):
    clock = 100.0
    expires_at = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)
    account = OzonAccount(id=1)
    other = OzonAccount(id=2)
    sent = asyncio.Event()
    release = asyncio.Event()
    attempts = []
    replies = {1: "ok", 2: "ok"}
    transaction_open = False

    @asynccontextmanager
    async def sessions():
        nonlocal transaction_open
        transaction_open = True

        async def scalars(_statement):
            return [account, other]

        yield SimpleNamespace(scalars=scalars)
        transaction_open = False

    @asynccontextmanager
    async def for_account(row, _settings):
        async def transport(request):
            assert request.url.path == "/v1/roles"
            assert not transaction_open
            attempts.append(row.id)
            if row.id == account.id:
                sent.set()
                await release.wait()
            if replies[row.id] == "offline":
                raise httpx.ConnectError("synthetic failure")
            return httpx.Response(200, json={
                "expires_at": expires_at.isoformat() if replies[row.id] == "ok" else None,
                "roles": [{"methods": sorted(STUDIO_METHODS)}],
            })

        async with httpx.AsyncClient(base_url="https://ozon.invalid", transport=httpx.MockTransport(transport)) as http:
            yield OzonClient(http)

    monkeypatch.setattr(OzonClient, "for_account", for_account)
    monkeypatch.setattr(ozon_key_status, "monotonic", lambda: clock)
    monitor = OzonKeyMonitor(sessions, Settings(_env_file=None))
    startup = asyncio.create_task(monitor._check_due())
    await sent.wait()
    manual = asyncio.create_task(monitor.check(account))
    await asyncio.sleep(0)
    release.set()
    await startup
    assert (await manual).expiry == "urgent"
    assert sorted(attempts) == [1, 2]

    clock += ozon_key_status.DAILY_SECONDS - 1
    await monitor._check_due()
    assert len(attempts) == 2
    clock += 1
    replies[1] = "offline"
    await monitor._check_due()
    status = monitor.status(1)
    assert status.connection == "unavailable"
    assert status.expires_at == expires_at and status.expiry == "urgent"
    assert len(attempts) == 4

    clock += ozon_key_status.RETRY_SECONDS - 1
    await monitor._check_due()
    assert len(attempts) == 4
    clock += 1
    replies[1] = "no_date"
    await monitor._check_due()
    assert attempts[-1] == 1 and len(attempts) == 5
    status = monitor.status(1)
    assert status.connection == "connected"
    assert status.expiry == "unknown" and status.expires_at is None


def test_key_status_api_restricts_access_and_preserves_account_settings(client, settings, monkeypatch):
    @asynccontextmanager
    async def for_account(account, _settings):
        def transport(request):
            assert request.url.path == "/v1/roles"
            if not account.is_test:
                return httpx.Response(403, text="private diagnostic")
            return httpx.Response(200, json={
                "expires_at": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
                "roles": [{"methods": sorted(STUDIO_METHODS), "name": "private diagnostic"}],
            })

        async with httpx.AsyncClient(base_url="https://ozon.invalid", transport=httpx.MockTransport(transport)) as http:
            yield OzonClient(http)

    monkeypatch.setattr(OzonClient, "for_account", for_account)
    statuses = f"{URL}/ozon-key-status"
    assert client.get(statuses).status_code == 401
    admin_id = login(client, settings.app_pin).json()["id"]
    accounts_url = f"{URL}/accounts"
    other = client.post(accounts_url, json={"name": "Второй", "code": "OT", "credential_slot": "main"}).json()
    accounts = client.get(accounts_url).json()
    test_id = next(account["id"] for account in accounts if account["is_test"])
    check = f"{accounts_url}/{test_id}/check-connection"
    employee_id = client.post("/api/users", json={"name": "Сотрудник"}).json()["id"]
    assert login(client, settings.app_pin, employee_id).is_success
    assert client.get(statuses).status_code == 403
    assert client.post(check).status_code == 403

    assert login(client, settings.app_pin, admin_id).is_success
    assert client.post(check, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    response = client.post(check)
    assert response.is_success and response.headers["cache-control"] == "no-store"
    status = response.json()
    assert set(status) == {"connection", "expiry", "expires_at", "checked_at"}
    assert status["connection"] == "connected" and status["expiry"] == "expiring"
    other_check = client.post(f"{accounts_url}/{other['id']}/check-connection")
    assert other_check.json()["connection"] == "rejected"
    assert "private diagnostic" not in other_check.text
    assert client.get(statuses).json() == {str(test_id): status, str(other["id"]): other_check.json()}
    assert client.post(f"{accounts_url}/9999/check-connection").status_code == 404
    assert client.get(accounts_url).json() == accounts
