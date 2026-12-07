"""Isolated local server launcher for automated browser UI verification.

Starts FastAPI serving ``frontend/dist`` on a dedicated localhost port with:
- an isolated temporary SQLite database and ``DATA_DIR`` under ``tmp/ui-verify/``
  (keeping ``./data/app.db`` untouched by default);
- all production Ozon API environment variables neutralized (empty string
  overrides ``.env`` so only the 4th test account ``OZON_TEST_*`` can be used);
- an ephemeral session ``APP_PIN`` generated at runtime (no hardcoded secrets).

Usage:
    uv run python scripts/ui_verify_server.py --reset
    uv run python scripts/ui_verify_server.py --port 8001
    uv run python scripts/ui_verify_server.py --use-dev-db
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import socket
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.engine import URL

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SANDBOX_DIR = PROJECT_ROOT / "tmp" / "ui-verify"
DEFAULT_FRONTEND_DIST_DIR = PROJECT_ROOT / "frontend" / "dist"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8001

# Neutralized via empty string so pydantic-settings cannot fall back to .env values.
PROD_OZON_ENV_KEYS: tuple[str, ...] = (
    "OZON_MAIN_CLIENT_ID",
    "OZON_MAIN_API_KEY",
    "OZON_OWNER1_CLIENT_ID",
    "OZON_OWNER1_API_KEY",
    "OZON_OWNER2_CLIENT_ID",
    "OZON_OWNER2_API_KEY",
)


@dataclass(frozen=True)
class VerifyServerConfig:
    """Resolved runtime configuration for the UI verification server."""

    host: str
    port: int
    mode: str
    pin: str
    data_dir: Path | None
    database_url: str | None
    env: dict[str, str]

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"


def generate_ephemeral_pin() -> str:
    """Generate a random 4-digit numeric PIN for a single verification session."""
    return f"{secrets.randbelow(10_000):04d}"


def find_available_port(
    host: str,
    preferred_port: int,
    *,
    max_attempts: int = 20,
) -> int:
    """Return ``preferred_port`` if free on ``host``, otherwise the next free port."""
    for offset in range(max_attempts):
        candidate = preferred_port + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, candidate))
            except OSError:
                continue
            return candidate
    raise OSError(
        f"No free TCP port found on {host} in range "
        f"{preferred_port}..{preferred_port + max_attempts - 1}."
    )


def build_sqlite_url(db_path: Path) -> str:
    """Build a cross-platform async SQLite URL from an absolute Path."""
    return URL.create(
        "sqlite+aiosqlite",
        database=db_path.resolve().as_posix(),
    ).render_as_string(hide_password=False)


def ensure_frontend_built(dist_dir: Path = DEFAULT_FRONTEND_DIST_DIR) -> Path:
    """Validate that frontend/dist/index.html exists before launching the server."""
    index_html = dist_dir / "index.html"
    if not index_html.is_file():
        raise FileNotFoundError(
            f"Frontend bundle not found at {index_html}. "
            "Run `cd frontend && npm run build` before launching UI verification."
        )
    return index_html


def reset_sandbox_dir(sandbox_dir: Path, *, project_root: Path = PROJECT_ROOT) -> Path:
    """Safely wipe and recreate the isolated sandbox directory."""
    resolved = sandbox_dir.resolve()
    root_resolved = project_root.resolve()
    if resolved == root_resolved or root_resolved not in resolved.parents:
        raise ValueError(
            f"Refusing to reset sandbox directory outside project root: {resolved}"
        )
    if resolved == (root_resolved / "data").resolve():
        raise ValueError("Refusing to reset the main ./data directory.")

    if resolved.exists():
        shutil.rmtree(resolved)
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def build_verify_config(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    sandbox_dir: Path = DEFAULT_SANDBOX_DIR,
    use_dev_db: bool = False,
    pin: str | None = None,
    base_env: Mapping[str, str] | None = None,
    project_root: Path = PROJECT_ROOT,
) -> VerifyServerConfig:
    """Build subprocess environment and resolved config for UI verification."""
    env = dict(os.environ if base_env is None else base_env)

    # Hard guard against touching production Ozon accounts (AGENTS.md invariant #2).
    for key in PROD_OZON_ENV_KEYS:
        env[key] = ""

    resolved_pin = (pin or "").strip() or generate_ephemeral_pin()
    env["APP_HOST"] = host
    env["APP_PORT"] = str(port)
    env["APP_PIN"] = resolved_pin

    pythonpath_entries = [str(project_root.resolve())]
    existing_pythonpath = env.get("PYTHONPATH", "").strip()
    if existing_pythonpath:
        pythonpath_entries.append(existing_pythonpath)
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)

    if use_dev_db:
        return VerifyServerConfig(
            host=host,
            port=port,
            mode="dev-db",
            pin=resolved_pin,
            data_dir=None,
            database_url=None,
            env=env,
        )

    resolved_sandbox = sandbox_dir.resolve()
    db_path = resolved_sandbox / "app.db"
    database_url = build_sqlite_url(db_path)

    env["DATA_DIR"] = str(resolved_sandbox)
    env["DATABASE_URL"] = database_url
    env["APP_SECRET_KEY"] = ""

    return VerifyServerConfig(
        host=host,
        port=port,
        mode="sandbox",
        pin=resolved_pin,
        data_dir=resolved_sandbox,
        database_url=database_url,
        env=env,
    )


def run_alembic_upgrade(env: Mapping[str, str], *, project_root: Path = PROJECT_ROOT) -> None:
    """Apply Alembic migrations against the configured target database."""
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(project_root),
        env=dict(env),
        check=True,
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Launch an isolated local Bookinistic Studio server for browser UI verification."
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 127.0.0.1).")
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="Bind port (default: 8001)."
    )
    parser.add_argument(
        "--sandbox-dir",
        type=Path,
        default=DEFAULT_SANDBOX_DIR,
        help="Isolated DATA_DIR path for sandbox mode (default: tmp/ui-verify).",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Wipe and recreate the sandbox directory before applying migrations.",
    )
    parser.add_argument(
        "--use-dev-db",
        action="store_true",
        help="Use the workspace's configured ./data/app.db instead of tmp/ui-verify (still strips prod Ozon keys).",
    )
    parser.add_argument(
        "--pin",
        default=None,
        help="Explicit session PIN (default: random ephemeral 4-digit PIN).",
    )
    parser.add_argument(
        "--skip-migrations",
        action="store_true",
        help="Skip running `alembic upgrade head` before starting uvicorn.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    args = parse_args(argv)

    try:
        ensure_frontend_built(DEFAULT_FRONTEND_DIST_DIR)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.reset and args.use_dev_db:
        print("ERROR: --reset cannot be combined with --use-dev-db.", file=sys.stderr)
        return 2

    if not args.use_dev_db:
        if args.reset:
            reset_sandbox_dir(args.sandbox_dir, project_root=PROJECT_ROOT)
        else:
            args.sandbox_dir.resolve().mkdir(parents=True, exist_ok=True)

    resolved_port = find_available_port(args.host, args.port)
    config = build_verify_config(
        host=args.host,
        port=resolved_port,
        sandbox_dir=args.sandbox_dir,
        use_dev_db=args.use_dev_db,
        pin=args.pin,
        project_root=PROJECT_ROOT,
    )

    if not args.skip_migrations:
        run_alembic_upgrade(config.env, project_root=PROJECT_ROOT)

    print(f"UI_VERIFY_URL={config.url}", flush=True)
    print(f"UI_VERIFY_PIN={config.pin}", flush=True)
    print(f"UI_VERIFY_MODE={config.mode}", flush=True)
    if config.data_dir is not None:
        print(f"UI_VERIFY_DATA_DIR={config.data_dir.as_posix()}", flush=True)

    # Apply isolated environment in-process and run uvicorn directly so SIGTERM
    # cleanly stops the server without leaving orphan child processes.
    os.environ.update(config.env)
    project_root_str = str(PROJECT_ROOT.resolve())
    if project_root_str not in sys.path:
        sys.path.insert(0, project_root_str)

    import uvicorn

    uvicorn.run("backend.main:app", host=config.host, port=config.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
