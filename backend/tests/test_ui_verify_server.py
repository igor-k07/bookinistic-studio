"""Unit tests for scripts/test_server.py."""

from __future__ import annotations

import os
import socket
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from backend.config import Settings
from backend.main import create_app
from scripts.publication_fixture import OfflineOzon
from scripts.test_server import (
    PROD_OZON_ENV_KEYS,
    build_sqlite_url,
    build_verify_config,
    ensure_frontend_built,
    find_available_port,
    generate_ephemeral_pin,
    load_manual_pin,
    main,
    reset_sandbox_dir,
    run_alembic_upgrade,
)


@pytest.mark.parametrize("offer_id", ["TSBK99001", "TSBK99002"])
async def test_offline_import_accepts_omitted_old_price(offer_id: str) -> None:
    ozon = OfflineOzon({"id": 1001, "offer_id": "TSBK99002", "price": "800", "old_price": "960"})

    submitted = await ozon.submit_product({"offer_id": offer_id, "name": "Книга", "price": "80"})
    task = await ozon.import_status(submitted["result"]["task_id"])
    result, = task["result"]["items"]
    assert result["status"] == "imported"
    assert result["errors"] == []

    product, = await ozon.product_info(offer_ids=[offer_id])
    assert product["price"] == "80"
    assert product["old_price"] == ""


def test_generate_ephemeral_pin_is_four_digits() -> None:
    pins = {generate_ephemeral_pin() for _ in range(25)}
    assert all(len(pin) == 4 and pin.isdigit() for pin in pins)
    assert len(pins) > 1


def test_manual_pin_requires_existing_env(tmp_path: Path) -> None:
    pin_file = tmp_path / ".env"
    with pytest.raises(ValueError, match=r"Create \.env"):
        load_manual_pin(pin_file)
    assert not pin_file.exists()

    pin_file.write_text("APP_PIN=\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"Set APP_PIN in \.env"):
        load_manual_pin(pin_file)


def test_manual_lan_reuses_pin_and_isolated_path(monkeypatch, tmp_path, capsys) -> None:
    (tmp_path / "index.html").touch()
    sandbox = tmp_path / "ui-manual"
    pin_file = tmp_path / ".env"
    pin = "0" + generate_ephemeral_pin()
    pin_file.write_text(f"APP_PIN={pin}\n", encoding="utf-8")
    monkeypatch.setattr("scripts.test_server.DEFAULT_FRONTEND_DIST_DIR", tmp_path)
    monkeypatch.setattr("scripts.test_server.MANUAL_SANDBOX_DIR", sandbox)
    monkeypatch.setattr("scripts.test_server.MANUAL_PIN_FILE", pin_file)
    monkeypatch.setattr(socket, "gethostname", lambda: "studio.local")
    for key in (*PROD_OZON_ENV_KEYS, "APP_HOST", "APP_PORT", "APP_SECRET_KEY",
                "DATA_DIR", "DATABASE_URL", "PYTHONPATH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OZON_MAIN_API_KEY", "masked")
    monkeypatch.setenv("APP_PIN", "ignored")

    def fixed_port(host, port, *, max_attempts):
        assert (host, port, max_attempts) == ("0.0.0.0", 8002, 1)
        return port

    calls = []

    def run(app, *, host, port):
        assert (app, host, port) == ("backend.main:app", "0.0.0.0", 8002)
        assert os.environ["OZON_MAIN_API_KEY"] == ""
        assert os.environ["DATABASE_URL"] == build_sqlite_url(sandbox / "app.db")
        calls.append(os.environ["APP_PIN"])

    monkeypatch.setattr("scripts.test_server.find_available_port", fixed_port)
    monkeypatch.setattr("uvicorn.run", run)
    assert main(["--manual-lan", "--skip-migrations"]) == 0
    (sandbox / "draft-data").touch()
    assert main(["--manual-lan", "--skip-migrations"]) == 0
    assert (sandbox / "draft-data").exists()
    assert calls == [pin] * 2
    stdout = capsys.readouterr().out
    assert "TEST_SERVER_LAN_URL=http://studio.local:8002" in stdout
    assert "TEST_SERVER_PIN_FILE=.env" in stdout
    assert "TEST_SERVER_PIN=" not in stdout
    assert pin not in stdout


def test_build_verify_config_sandbox_isolates_db_and_strips_prod_ozon_keys(
    tmp_path: Path,
) -> None:
    sandbox_dir = tmp_path / "ui-verify"
    base_env = {
        "PATH": "/usr/bin",
        "OZON_TEST_CLIENT_ID": "test-client",
        "OZON_TEST_API_KEY": "test-key",
        "OZON_MAIN_CLIENT_ID": "prod-client",
        "OZON_MAIN_API_KEY": "prod-key",
        "OZON_OWNER1_CLIENT_ID": "owner1-client",
        "OZON_OWNER1_API_KEY": "owner1-key",
        "OZON_OWNER2_CLIENT_ID": "owner2-client",
        "OZON_OWNER2_API_KEY": "owner2-key",
        "APP_SECRET_KEY": "prod-secret",
    }

    cfg = build_verify_config(
        sandbox_dir=sandbox_dir,
        base_env=base_env,
        project_root=tmp_path,
    )

    assert cfg.mode == "sandbox"
    assert cfg.url == "http://127.0.0.1:8001"
    assert len(cfg.pin) == 4 and cfg.pin.isdigit()
    assert cfg.data_dir == sandbox_dir.resolve()
    assert cfg.database_url == build_sqlite_url(sandbox_dir / "app.db")
    assert cfg.env["DATA_DIR"] == str(sandbox_dir.resolve())
    assert cfg.env["DATABASE_URL"] == cfg.database_url
    assert cfg.env["APP_PIN"] == cfg.pin
    assert cfg.env["APP_SECRET_KEY"] == ""
    assert cfg.env["OZON_TEST_CLIENT_ID"] == "test-client"
    assert cfg.env["OZON_TEST_API_KEY"] == "test-key"

    for prod_key in PROD_OZON_ENV_KEYS:
        assert cfg.env[prod_key] == ""


def test_build_verify_config_dev_db_still_strips_prod_ozon_keys(tmp_path: Path) -> None:
    base_env = {
        "OZON_MAIN_API_KEY": "prod-key",
        "OZON_OWNER2_API_KEY": "owner2-key",
        "DATA_DIR": "./data",
    }

    cfg = build_verify_config(
        use_dev_db=True,
        pin="7391",
        base_env=base_env,
        project_root=tmp_path,
    )

    assert cfg.mode == "dev-db"
    assert cfg.data_dir is None
    assert cfg.database_url is None
    assert cfg.pin == "7391"
    assert cfg.env["DATA_DIR"] == "./data"
    for prod_key in PROD_OZON_ENV_KEYS:
        assert cfg.env[prod_key] == ""


def test_ensure_frontend_built_raises_clear_error_when_missing(tmp_path: Path) -> None:
    missing_dist = tmp_path / "dist"
    with pytest.raises(FileNotFoundError, match="npm run build"):
        ensure_frontend_built(missing_dist)

    missing_dist.mkdir()
    index = missing_dist / "index.html"
    index.write_text("<!doctype html>", encoding="utf-8")
    assert ensure_frontend_built(missing_dist) == index


def test_reset_sandbox_dir_wipes_old_files_and_guards_data_dir(tmp_path: Path) -> None:
    sandbox = tmp_path / "tmp" / "ui-verify"
    sandbox.mkdir(parents=True)
    stale_file = sandbox / "stale.db"
    stale_file.write_text("old", encoding="utf-8")

    reset_sandbox_dir(sandbox, project_root=tmp_path)
    assert sandbox.is_dir()
    assert not stale_file.exists()

    with pytest.raises(ValueError, match="main ./data"):
        reset_sandbox_dir(tmp_path / "data", project_root=tmp_path)

    with pytest.raises(ValueError, match="outside project root"):
        reset_sandbox_dir(tmp_path.parent, project_root=tmp_path)


def test_main_rejects_reset_with_use_dev_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<!doctype html>", encoding="utf-8")
    monkeypatch.setattr("scripts.test_server.DEFAULT_FRONTEND_DIST_DIR", dist_dir)

    exit_code = main(["--reset", "--use-dev-db"])
    assert exit_code == 2


def test_find_available_port_skips_occupied_port() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_port = blocker.getsockname()[1]

        chosen = find_available_port("127.0.0.1", occupied_port, max_attempts=10)
        assert chosen > occupied_port
        assert chosen < occupied_port + 10
        with pytest.raises(OSError):
            find_available_port("127.0.0.1", occupied_port, max_attempts=1)


def test_sandbox_migrations_boot_and_ephemeral_pin_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox_dir = tmp_path / "tmp" / "ui-verify"
    sandbox_dir.mkdir(parents=True)
    cfg = build_verify_config(sandbox_dir=sandbox_dir)
    run_alembic_upgrade(cfg.env)

    assert (sandbox_dir / "app.db").is_file()

    fake_env_file = tmp_path / ".env"
    fake_env_file.write_text(
        "OZON_MAIN_API_KEY=should-be-masked\nOZON_OWNER1_API_KEY=should-be-masked\n",
        encoding="utf-8",
    )
    for key, value in cfg.env.items():
        if key in PROD_OZON_ENV_KEYS or key in {
            "APP_PIN",
            "APP_SECRET_KEY",
            "DATA_DIR",
            "DATABASE_URL",
        }:
            monkeypatch.setenv(key, value)

    settings = Settings(_env_file=fake_env_file)
    assert settings.ozon_main_api_key == ""
    assert settings.ozon_owner1_api_key == ""
    assert settings.app_pin == cfg.pin

    with TestClient(create_app(settings=settings)) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        employees = client.get("/api/auth/employees")
        assert employees.status_code == 200
        user_id = employees.json()[0]["id"]

        login_resp = client.post("/api/auth/login", json={"pin": cfg.pin, "user_id": user_id})
        assert login_resp.status_code == 200
        assert login_resp.json()["role"] == "admin"

        accounts_resp = client.get("/api/settings/accounts")
        assert accounts_resp.status_code == 200
        accounts = accounts_resp.json()
        assert any(acc["code"] == "TS" and acc["is_test"] is True for acc in accounts)


@pytest.mark.parametrize("args", [[], ["--reset", "--use-dev-db"], ["--reset", "--manual-lan"],
                                  ["--reset", "--sandbox-dir", "data"], ["--reset", "--host", "0.0.0.0"]])
def test_publication_fixture_requires_a_fresh_local_sandbox(args):
    assert main(["--publication-fixture", *args]) == 2
