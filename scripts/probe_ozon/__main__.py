"""Module execution entrypoint: ``uv run python -m scripts.probe_ozon``."""

from __future__ import annotations

import asyncio

from scripts.probe_ozon.cli import main_async, parse_args

if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async(parse_args())))

