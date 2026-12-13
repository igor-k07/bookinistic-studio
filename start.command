#!/bin/bash
set -euo pipefail

cd -- "$(dirname -- "$0")"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

if ! command -v uv >/dev/null 2>&1; then
    echo "Install uv from https://docs.astral.sh/uv/getting-started/installation/ and retry." >&2
    exit 1
fi

uv run --locked --no-dev --inexact python -m backend.launch backup
uv run --locked --no-dev --inexact alembic upgrade head
exec /usr/bin/caffeinate -i uv run --locked --no-dev --inexact python -m backend.launch serve
