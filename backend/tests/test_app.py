"""Tests for FastAPI scaffold, settings loading, /api/health, and strict SPA serving."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.config import PROJECT_ROOT, Settings
from backend.main import (
    ASSETS_CACHE_CONTROL,
    INDEX_CACHE_CONTROL,
    _safe_resolve_dist_file,
    create_app,
)


@pytest.fixture()
def dist_dir(tmp_path: Path) -> Path:
    """Create a minimal synthetic frontend/dist directory for isolated tests."""
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)

    (dist / "index.html").write_text(
        "<!doctype html><html><body>SPA INDEX</body></html>",
        encoding="utf-8",
    )
    (dist / "favicon.svg").write_text("<svg></svg>", encoding="utf-8")
    (assets / "app-abc123.js").write_text("console.log('ok');", encoding="utf-8")

    # File outside dist to verify path traversal protection
    (tmp_path / "outside_secret.txt").write_text("TOP_SECRET", encoding="utf-8")
    return dist


@pytest.fixture()
def client(dist_dir: Path) -> TestClient:
    """Create TestClient backed by an isolated FastAPI app and synthetic dist_dir."""
    settings = Settings(_env_file=None)
    app = create_app(settings=settings, frontend_dist_dir=dist_dir)
    return TestClient(app)


def test_settings_cover_all_env_example_variables() -> None:
    """Every key documented in .env.example must exist as a Settings field."""
    env_example = PROJECT_ROOT / ".env.example"
    lines = env_example.read_text(encoding="utf-8").splitlines()

    env_keys = [
        line.split("=", 1)[0].strip()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#") and "=" in line
    ]
    assert env_keys, ".env.example must define environment variables"

    field_names = set(Settings.model_fields.keys())
    missing = [key for key in env_keys if key.lower() not in field_names]
    assert missing == [], f"Missing Settings fields for .env.example keys: {missing}"


def test_settings_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings should parse typed environment overrides and never hardcode secrets."""
    monkeypatch.delenv("APP_PIN", raising=False)
    monkeypatch.delenv("APP_SECRET_KEY", raising=False)
    default_settings = Settings(_env_file=None)
    assert default_settings.app_pin == ""
    assert default_settings.app_secret_key == ""

    monkeypatch.setenv("APP_PIN", "9876")
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("APP_TIMEZONE", "Asia/Yekaterinburg")
    monkeypatch.setenv("BACKUP_KEEP_COUNT", "30")
    monkeypatch.setenv("AI_DAILY_REQUEST_LIMIT", "500")
    monkeypatch.setenv("MEDIA_MAX_CONCURRENT_JOBS", "2")
    monkeypatch.setenv("OZON_NEGATIVE_CACHE_TTL_DAYS", "45")

    settings = Settings(_env_file=None)
    assert settings.app_pin == "9876"
    assert settings.app_port == 8080
    assert settings.app_timezone == "Asia/Yekaterinburg"
    assert settings.backup_keep_count == 30
    assert settings.ai_daily_request_limit == 500
    assert settings.media_max_concurrent_jobs == 2
    assert settings.ozon_negative_cache_ttl_days == 45


def test_health_endpoint(client: TestClient) -> None:
    """GET /api/health returns 200 with expected JSON structure."""
    response = client.get("/api/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["app"] == "bookinistic-studio"
    assert payload["frontend_built"] is True
    assert payload["timezone"] == "Europe/Moscow"


def test_health_reports_missing_frontend_build(tmp_path: Path) -> None:
    """GET /api/health reports frontend_built=False when dist/index.html is absent."""
    empty_dist = tmp_path / "empty_dist"
    empty_dist.mkdir()
    app = create_app(settings=Settings(_env_file=None), frontend_dist_dir=empty_dist)
    test_client = TestClient(app)

    response = test_client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["frontend_built"] is False

    root_response = test_client.get("/")
    assert root_response.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/api",
        "/api/",
        "/api/does-not-exist",
        "/api/v1/items/123",
        "/media",
        "/media/",
        "/media/uploads/2026-12/photo/orig.jpg",
    ],
)
def test_reserved_prefixes_never_fallback_to_index(
    client: TestClient,
    path: str,
) -> None:
    """/api/* and /media/* must always return real JSON 404 for every HTTP method."""
    for method in ("GET", "POST", "PATCH", "DELETE"):
        response = client.request(method, path)
        assert response.status_code == 404, f"{method} {path} returned {response.status_code}"
        assert "application/json" in response.headers["content-type"]
        assert "SPA INDEX" not in response.text


def test_existing_api_endpoint_returns_405_on_wrong_method(client: TestClient) -> None:
    """Existing API routes still return 405 Method Not Allowed on unsupported methods."""
    response = client.post("/api/health")
    assert response.status_code == 405
    assert "application/json" in response.headers["content-type"]


def test_spa_root_and_client_routes_serve_index_with_no_cache(
    client: TestClient,
) -> None:
    """Root, /index.html, and client-side SPA routes return index.html with no-cache."""
    for path in ("/", "/index.html", "/items/42", "/settings/accounts"):
        response = client.get(path)
        assert response.status_code == 200
        assert "SPA INDEX" in response.text
        assert response.headers["cache-control"] == INDEX_CACHE_CONTROL


def test_assets_served_with_immutable_cache_and_missing_asset_is_404(
    client: TestClient,
) -> None:
    """Existing /assets/* files have immutable Cache-Control; missing assets return 404."""
    ok_resp = client.get("/assets/app-abc123.js")
    assert ok_resp.status_code == 200
    assert "console.log('ok')" in ok_resp.text
    assert ok_resp.headers["cache-control"] == ASSETS_CACHE_CONTROL

    missing_resp = client.get("/assets/nonexistent.js")
    assert missing_resp.status_code == 404
    assert "SPA INDEX" not in missing_resp.text


def test_path_traversal_blocked_directly_and_via_http(
    client: TestClient,
    dist_dir: Path,
) -> None:
    """Path traversal via .., encoded %2e%2e, backslashes, or symlinks is blocked."""
    # Direct helper checks
    assert _safe_resolve_dist_file(dist_dir.resolve(), "../outside_secret.txt") is None
    assert (
        _safe_resolve_dist_file(dist_dir.resolve(), "assets/../../outside_secret.txt")
        is None
    )
    assert _safe_resolve_dist_file(dist_dir.resolve(), r"..\outside_secret.txt") is None
    assert _safe_resolve_dist_file(dist_dir.resolve(), "index.html\x00.txt") is None

    # Encoded traversal over HTTP
    for bad_path in (
        "/%2e%2e/outside_secret.txt",
        "/assets/%2e%2e/%2e%2e/outside_secret.txt",
        "/..%5coutside_secret.txt",
    ):
        resp = client.get(bad_path)
        assert resp.status_code == 404
        assert "TOP_SECRET" not in resp.text

    # Symlink inside dist pointing outside dist_dir
    symlink_path = dist_dir / "leak.txt"
    symlink_path.symlink_to(dist_dir.parent / "outside_secret.txt")
    assert _safe_resolve_dist_file(dist_dir.resolve(), "leak.txt") is None

    symlink_resp = client.get("/leak.txt")
    assert symlink_resp.status_code == 404
    assert "TOP_SECRET" not in symlink_resp.text

