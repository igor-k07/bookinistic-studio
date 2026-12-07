"""PIN authentication and employee management against a migrated database."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from fastapi.testclient import TestClient
from httpx import Response

from backend.config import Settings
from backend.main import create_app
from backend.services import auth
from backend.tests.factories import make_alembic_config


@pytest.fixture()
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.delenv("APP_PIN", raising=False)
    monkeypatch.delenv("APP_SECRET_KEY", raising=False)
    data_dir = tmp_path / "data"
    database_url = f"sqlite+aiosqlite:///{(data_dir / 'app.db').as_posix()}"
    command.upgrade(make_alembic_config(database_url), "head")
    env_file = tmp_path / ".env"
    pin = f"0{secrets.randbelow(10**8):08d}"
    env_file.write_text(f"APP_PIN={pin}\nAPP_SECRET_KEY=\n", encoding="utf-8")
    return Settings(_env_file=env_file, database_url=database_url, data_dir=data_dir)


@pytest.fixture()
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings=settings)) as test_client:
        yield test_client


def login(client: TestClient, pin: str, user_id: int | None = None) -> Response:
    if user_id is None:
        choices = client.get("/api/auth/employees").json()
        assert len(choices) == 1
        assert set(choices[0]) == {"id", "name"}
        user_id = choices[0]["id"]
    return client.post("/api/auth/login", json={"pin": pin, "user_id": user_id})


def test_login_sets_cookie_and_session_survives_restart(settings: Settings) -> None:
    with TestClient(create_app(settings=settings)) as client:
        response = login(client, settings.app_pin)
        assert response.status_code == 200
        employee = response.json()
        assert employee["name"] == "Администратор"
        assert employee["role"] == "admin"
        cookies = client.cookies
        header = response.headers["set-cookie"]
        assert "HttpOnly" in header
        assert "SameSite=strict" in header
        assert "Max-Age=2592000" in header
        assert client.get("/api/auth/me").json() == employee

    assert (settings.resolved_data_dir / ".secret_key").is_file()
    with TestClient(create_app(settings=settings)) as client:
        client.cookies.update(cookies)
        assert client.get("/api/auth/me").json() == employee
        assert client.get("/api/jobs/status").status_code == 200
        assert client.post("/api/auth/logout").status_code == 204
        assert client.get("/api/auth/me").status_code == 401


def test_wrong_pin_does_not_set_cookie(client: TestClient, settings: Settings) -> None:
    response = login(client, settings.app_pin + "0")
    assert response.status_code == 401
    assert response.json()["detail"] == "Неверный PIN"
    assert "set-cookie" not in response.headers
    assert client.get("/api/auth/me").status_code == 401


def test_empty_configured_pin_disables_login(settings: Settings) -> None:
    with TestClient(create_app(settings=settings.model_copy(update={"app_pin": ""}))) as client:
        response = login(client, "")
        assert response.status_code == 503
        assert "set-cookie" not in response.headers


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/auth/me"),
        ("GET", "/api/users"),
        ("POST", "/api/users"),
        ("DELETE", "/api/users/1"),
        ("GET", "/api/jobs"),
        ("GET", "/api/jobs/status"),
        ("POST", "/api/jobs/1/cancel"),
        ("GET", "/api/backups"),
        ("POST", "/api/backups"),
        ("GET", "/api/backups/latest/download"),
    ],
)
def test_business_endpoints_require_session(client: TestClient, method: str, path: str) -> None:
    assert client.request(method, path).status_code == 401


def test_tampered_and_expired_sessions_are_rejected(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert login(client, settings.app_pin).status_code == 200
    token = client.cookies[auth.SESSION_COOKIE]
    payload, signature = token.rsplit(".", 1)
    client.cookies.clear()
    client.cookies.set(auth.SESSION_COOKIE, f"999.{payload.split('.')[1]}.{signature}")
    assert client.get("/api/auth/me").status_code == 401

    client.cookies.set(auth.SESSION_COOKIE, token)
    expires_at = int(payload.split(".")[1])
    monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: expires_at))
    assert client.get("/api/auth/me").status_code == 401


def test_employee_administration_and_deactivation(client: TestClient, settings: Settings) -> None:
    admin = login(client, settings.app_pin).json()
    admin_cookie = client.cookies[auth.SESSION_COOKIE]
    assert client.delete(f"/api/users/{admin['id']}").status_code == 409
    assert client.post("/api/users", json={"name": "  "}).status_code == 422
    response = client.post("/api/users", json={"name": "  Анна  ", "role": "admin"})
    assert response.status_code == 201
    employee = response.json()
    assert employee["name"] == "Анна"
    assert employee["role"] == "manager"
    assert employee["is_active"] is True
    assert employee in client.get("/api/users").json()

    employee_id = employee["id"]
    assert login(client, settings.app_pin, employee_id).status_code == 200
    employee_cookie = client.cookies[auth.SESSION_COOKIE]
    assert client.get("/api/jobs/status").status_code == 200
    assert client.get("/api/users").status_code == 403
    assert client.post("/api/users", json={"name": "Пётр"}).status_code == 403
    assert client.delete(f"/api/users/{admin['id']}").status_code == 403

    client.cookies.clear()
    client.cookies.set(auth.SESSION_COOKIE, admin_cookie)
    cross_site = client.delete(
        f"/api/users/{employee_id}", headers={"Sec-Fetch-Site": "same-site"},
    )
    assert cross_site.status_code == 403
    assert client.delete(f"/api/users/{employee_id}").status_code == 204
    assert client.delete(f"/api/users/{employee_id}").status_code == 204
    assert {**employee, "is_active": False} in client.get("/api/users").json()
    assert client.get("/api/auth/employees").json() == [
        {"id": admin["id"], "name": admin["name"]},
    ]

    client.cookies.set(auth.SESSION_COOKIE, employee_cookie)
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/backups").status_code == 401
    assert login(client, settings.app_pin, employee_id).status_code == 401


def test_configured_signing_key_and_secure_cookie_on_https(settings: Settings) -> None:
    configured_key = secrets.token_hex(32)
    configured = settings.model_copy(update={"app_secret_key": configured_key})
    with TestClient(create_app(settings=configured), base_url="https://testserver") as client:
        response = login(client, configured.app_pin)
        assert response.status_code == 200
        assert "Secure" in response.headers["set-cookie"]
        assert auth.session_user_id(
            configured_key.encode("utf-8"), client.cookies[auth.SESSION_COOKIE],
        ) == response.json()["id"]
    assert not (settings.resolved_data_dir / ".secret_key").exists()
