#!/bin/bash
set -eu

cd -- "$(dirname -- "$0")"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

if ! command -v uv >/dev/null 2>&1; then
    echo "Install uv from https://docs.astral.sh/uv/getting-started/installation/ and retry." >&2
    exit 1
fi

status=0
uv run --locked --no-dev --inexact python -m backend.rotate_ozon_key "$@" || status=$?
if [ -t 0 ]; then
    read -r -p "Press Enter to close..." || true
fi
exit "$status"
