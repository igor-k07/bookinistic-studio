"""Export the FastAPI OpenAPI schema directly from app.openapi() without starting a server."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.main import app  # noqa: E402


def get_openapi_schema() -> dict[str, Any]:
    """Return the OpenAPI schema dictionary from the FastAPI application."""
    return app.openapi()


def export_openapi_schema(output_path: Path | None = None) -> dict[str, Any]:
    """Export app.openapi() as UTF-8 JSON to output_path or stdout."""
    schema = get_openapi_schema()
    serialized = json.dumps(schema, ensure_ascii=False, indent=2) + "\n"

    if output_path is not None:
        resolved = output_path.resolve()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(serialized, encoding="utf-8")
    else:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        sys.stdout.write(serialized)

    return schema


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export FastAPI OpenAPI JSON directly from app.openapi().",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Target JSON file path (writes to stdout if omitted).",
    )
    args = parser.parse_args(argv)
    export_openapi_schema(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

