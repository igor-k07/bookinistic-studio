"""Desktop launch, LAN QR, and release archive contracts."""

import os
import secrets
import sqlite3
import stat
import subprocess
import sys
from base64 import b64decode
from contextlib import closing
from datetime import UTC, datetime
from io import BytesIO
from ipaddress import IPv4Address
from pathlib import Path
from zipfile import ZipFile

import pytest
import zxingcpp
from alembic import command
from fastapi.testclient import TestClient
from PIL import Image

from backend.api.lan import connection_urls
from backend.config import Settings
from backend.launch import backup_before_start
from backend.main import create_app
from backend.services import backup, lan
from backend.tests.factories import make_alembic_config
from scripts.build_release import ROOT, TOP_LEVEL, package_release


def test_lan_urls_filter_sort_and_deduplicate_addresses(monkeypatch):
    monkeypatch.setattr(lan.sys, "platform", "darwin")
    monkeypatch.setattr(lan, "_mac_addresses", lambda: [
        IPv4Address(address) for address in
        ("192.168.10.2", "10.0.0.10", "10.0.0.2", "10.0.0.2", "127.0.0.1",
         "172.20.0.1", "172.32.0.1", "169.254.1.1", "8.8.8.8")
    ])
    assert lan.lan_urls("0.0.0.0", 8002) == [
        "http://10.0.0.2:8002",
        "http://10.0.0.10:8002",
        "http://172.20.0.1:8002",
        "http://192.168.10.2:8002",
    ]
    assert lan.lan_urls("10.0.0.10", 8000) == ["http://10.0.0.10:8000"]
    assert lan.lan_urls("127.0.0.1", 8000) == []


def test_lan_urls_include_rfc1918_172_16_network(monkeypatch):
    monkeypatch.setattr(lan.sys, "platform", "darwin")
    monkeypatch.setattr(lan, "_mac_addresses", lambda: [
        IPv4Address(address) for address in (
            "172.15.255.254",
            "172.16.0.1",
            "172.28.103.115",
            "172.31.255.254",
            "172.32.0.1",
            "100.64.0.1",
        )
    ])
    assert lan.lan_urls("0.0.0.0", 8000) == [
        "http://172.16.0.1:8000",
        "http://172.28.103.115:8000",
        "http://172.31.255.254:8000",
    ]
    assert lan.lan_urls("172.28.103.115", 8000) == ["http://172.28.103.115:8000"]


def test_lan_api_requires_session_and_qr_encodes_each_url(tmp_path):
    database_url = f"sqlite+aiosqlite:///{(tmp_path / 'app.db').as_posix()}"
    command.upgrade(make_alembic_config(database_url), "head")
    pin = str(secrets.randbelow(9000) + 1000)
    settings = Settings(_env_file=None, data_dir=tmp_path, database_url=database_url, app_pin=pin)
    app = create_app(settings=settings)
    urls = ["http://10.0.0.2:8000", "http://192.168.1.2:8000"]
    app.dependency_overrides[connection_urls] = lambda: urls

    with TestClient(app) as client:
        assert client.get("/api/lan").status_code == 401
        employee = client.get("/api/auth/employees").json()[0]
        assert client.post("/api/auth/login", json={"pin": pin, "user_id": employee["id"]}).is_success
        response = client.get("/api/lan")
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        connections = response.json()
        assert [connection["url"] for connection in connections] == urls

        for connection in connections:
            with Image.open(BytesIO(b64decode(connection["qr_png_base64"]))) as qr:
                assert zxingcpp.read_barcode(qr).text == connection["url"]

        urls.clear()
        assert client.get("/api/lan").json() == []


async def test_pre_migration_backup_is_preserved_on_restart(tmp_path):
    db_file = tmp_path / "app.db"
    database_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    settings = Settings(_env_file=None, data_dir=tmp_path, database_url=database_url)
    await backup_before_start(settings)
    assert not db_file.exists()

    with closing(sqlite3.connect(db_file)) as db:
        db.execute("CREATE TABLE preexisting_book (title text)")
        db.execute("INSERT INTO preexisting_book VALUES ('Старая книга')")
        db.commit()

    await backup_before_start(settings)
    [checkpoint] = (tmp_path / "backups" / "pre-migration").glob("*.db")
    command.upgrade(make_alembic_config(database_url), "head")
    await backup_before_start(settings)

    with closing(sqlite3.connect(checkpoint)) as db:
        assert db.execute("SELECT title FROM preexisting_book").fetchone() == ("Старая книга",)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name = 'alembic_version'").fetchone()


async def test_pre_migration_backup_keeps_original_data_on_same_day_retry(tmp_path, monkeypatch):
    fixed_now = datetime.now(UTC)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz)

    monkeypatch.setattr(backup, "datetime", FixedDateTime)
    db_file = tmp_path / "app.db"
    database_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    settings = Settings(_env_file=None, data_dir=tmp_path, database_url=database_url, backup_keep_count=1)
    revision = "0008_require_intake_fields"
    command.upgrade(make_alembic_config(database_url), revision)
    with closing(sqlite3.connect(db_file)) as db:
        db.execute("CREATE TABLE preexisting_book (title text)")
        db.execute("INSERT INTO preexisting_book VALUES ('Старая книга')")
        db.commit()

    checkpoints_dir = tmp_path / "backups" / "pre-migration"
    await backup_before_start(settings)
    [original] = checkpoints_dir.glob("*.db")

    with closing(sqlite3.connect(db_file)) as db:
        db.execute("UPDATE preexisting_book SET title = 'Изменённая книга'")
        db.commit()
    await backup_before_start(settings)

    with closing(sqlite3.connect(f"{original.as_uri()}?mode=ro", uri=True)) as db:
        assert db.execute("SELECT title FROM preexisting_book").fetchone() == ("Старая книга",)
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (revision,)

    [retry] = set(checkpoints_dir.glob("*.db")) - {original}
    with closing(sqlite3.connect(f"{retry.as_uri()}?mode=ro", uri=True)) as db:
        assert db.execute("SELECT title FROM preexisting_book").fetchone() == ("Изменённая книга",)
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (revision,)


def test_release_contains_runtime_and_assets_without_private_files(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "data").mkdir()
    for name in ("index.html", "assets/app.js", ".env", "assets/.env.local", "data/app.db"):
        (dist / name).write_text("test", encoding="utf-8")
    output = tmp_path / "studio.zip"
    package_release(ROOT, dist, output)
    with ZipFile(output) as archive:
        names = set(archive.namelist())
        assert {"uv.lock", "start.bat", "start.command", "setup_windows.bat", ".env.example",
                "backend/launch.py", "rotate_ozon_key.bat", "rotate_ozon_key.command",
                "backend/rotate_ozon_key.py", "frontend/dist/index.html", "frontend/dist/assets/app.js"} <= names
        assert all(not {"data", ".env", ".env.local", "tests", "node_modules"}.intersection(Path(name).parts)
                   for name in names)
        assert archive.testzip() is None

    secret = tmp_path / ".env"
    secret.write_text("test", encoding="utf-8")
    try:
        (dist / "assets" / "leaked.js").symlink_to(secret)
    except OSError as exc:
        if sys.platform == "win32" and exc.winerror == 1314:
            pytest.skip("Windows user cannot create symbolic links")
        raise
    with pytest.raises(ValueError, match="linked file"):
        package_release(ROOT, dist, output)
    with ZipFile(output) as archive:
        assert "frontend/dist/assets/leaked.js" not in archive.namelist()


@pytest.mark.parametrize("filename, eol", [
    ("start.bat", b"\r\n"),
    ("setup_windows.bat", b"\r\n"),
    ("start.command", b"\n"),
    ("rotate_ozon_key.bat", b"\r\n"),
    ("rotate_ozon_key.command", b"\n"),
])
@pytest.mark.parametrize("location", ["checkout", "archive", "archive-from-mixed-eol"])
def test_desktop_launcher_line_endings(tmp_path, filename, eol, location):
    source = ROOT / filename
    if location == "checkout":
        data = source.read_bytes()
        if filename.endswith(".command") and os.name != "nt":
            assert source.stat().st_mode & stat.S_IXUSR
    else:
        root = ROOT
        if location == "archive-from-mixed-eol":
            root = tmp_path / "source"
            root.mkdir()
            for name in TOP_LEVEL:
                (root / name).write_bytes(b"first\nsecond\r\nthird\r")
        dist = tmp_path / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("<html></html>", encoding="utf-8")
        output = tmp_path / "release.zip"
        package_release(root, dist, output)
        with ZipFile(output) as archive:
            data = archive.read(filename)
            if filename.endswith(".command") and location == "archive":
                entry = archive.getinfo(filename)
                assert entry.create_system == 3
                assert (entry.external_attr >> 16) & stat.S_IXUSR

    assert eol in data, f"{location}: {filename} has no {eol!r} line endings"
    remainder = data.replace(eol, b"")
    assert b"\r" not in remainder and b"\n" not in remainder, (
        f"{location}: {filename} contains line endings other than {eol!r}"
    )
    if location == "archive-from-mixed-eol":
        assert data == eol.join((b"first", b"second", b"third", b""))


def test_release_migrates_a_clean_database(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")
    output = tmp_path / "release.zip"
    package_release(ROOT, dist, output)
    extracted = tmp_path / "extracted"
    with ZipFile(output) as archive:
        archive.extractall(extracted)

    database = extracted / "data" / "app.db"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=extracted,
        env={**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{database.as_posix()}"},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT COUNT(*) FROM ozon_category_attributes").fetchone()[0] > 0
