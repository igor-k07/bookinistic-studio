"""Tests for exporting FastAPI OpenAPI schema and generated TypeScript contract."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.config import PROJECT_ROOT
from scripts.export_openapi import export_openapi_schema, get_openapi_schema, main


def test_openapi_schema_exposes_health_and_hides_spa_fallback() -> None:
    """app.openapi() includes /api/health + HealthResponse and excludes SPA fallback."""
    schema = get_openapi_schema()

    assert schema["openapi"].startswith("3.")
    assert schema["info"]["title"] == "Букинистика / Ozon Studio"
    assert "/api/health" in schema["paths"]
    assert "/{full_path:path}" not in schema["paths"]
    assert "HealthResponse" in schema["components"]["schemas"]

    health_props = schema["components"]["schemas"]["HealthResponse"]["properties"]
    assert set(health_props.keys()) == {
        "status",
        "app",
        "version",
        "timezone",
        "frontend_built",
    }


def test_export_openapi_schema_writes_utf8_json_file(tmp_path: Path) -> None:
    """export_openapi_schema writes valid UTF-8 JSON with unescaped Cyrillic."""
    target = tmp_path / "nested" / "openapi.json"
    schema = export_openapi_schema(target)

    assert target.is_file()
    raw_text = target.read_text(encoding="utf-8")
    assert "Букинистика / Ozon Studio" in raw_text
    assert json.loads(raw_text) == schema


def test_export_openapi_cli_writes_json_to_stdout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI without --output writes valid OpenAPI JSON to stdout."""
    exit_code = main([])
    assert exit_code == 0

    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert "/api/health" in parsed["paths"]
    assert "HealthResponse" in parsed["components"]["schemas"]


def test_generated_ts_schema_contains_health_types() -> None:
    """frontend/src/api/schema.d.ts is present and reflects /api/health."""
    schema_dts = PROJECT_ROOT / "frontend" / "src" / "api" / "schema.d.ts"
    assert schema_dts.is_file(), (
        "frontend/src/api/schema.d.ts not found; run 'cd frontend && npm run generate:api'"
    )
    content = schema_dts.read_text(encoding="utf-8")
    assert '"/api/health"' in content
    assert "HealthResponse:" in content
    assert "frontend_built: boolean;" in content

