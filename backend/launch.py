"""Shared preflight and server entrypoint for the desktop launchers."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Iterator
from contextlib import contextmanager

from backend.config import DEFAULT_FRONTEND_DIST_DIR, PROJECT_ROOT, Settings, get_settings


async def backup_before_start(settings: Settings) -> None:
    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.script import ScriptDirectory

    from backend.db.session import create_db_engine, ensure_sqlite_parent_dir
    from backend.services.backup import create_pre_migration_backup, run_startup_backup_if_due

    database = ensure_sqlite_parent_dir(settings.database_url)
    if database is None or not database.exists():
        print("No existing SQLite file to back up.")
        return

    engine = create_db_engine(settings.database_url)
    backups_dir = settings.resolved_data_dir / "backups"
    backup_options = {
        "keep_count": settings.backup_keep_count,
        "timezone_name": settings.app_timezone,
    }
    try:
        migrations = ScriptDirectory.from_config(Config(PROJECT_ROOT / "alembic.ini"))
        async with engine.connect() as connection:
            current = await connection.run_sync(
                lambda conn: MigrationContext.configure(conn).get_current_heads()
            )

        if set(current) != set(migrations.get_heads()):
            checkpoint = await create_pre_migration_backup(engine, backups_dir / "pre-migration")
            print(f"Pre-migration backup: {checkpoint}")

        daily = await run_startup_backup_if_due(engine, backups_dir, **backup_options)
        print(f"{'Created' if daily.created else 'Recent'} daily backup: {daily.backup.path}")
    finally:
        await engine.dispose()


@contextmanager
def _desktop_console() -> Iterator[bool]:
    if sys.platform != "win32":
        yield sys.stdout.isatty()
        return

    import ctypes as c
    from ctypes import wintypes as w

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [w.DWORD]
    kernel.GetStdHandle.restype = w.HANDLE
    kernel.GetConsoleMode.argtypes = [w.HANDLE, c.POINTER(w.DWORD)]
    kernel.SetConsoleMode.argtypes = [w.HANDLE, w.DWORD]
    kernel.SetThreadExecutionState.argtypes = [w.DWORD]
    kernel.SetThreadExecutionState.restype = w.DWORD

    continuous, system_required = 0x80000000, 0x00000001
    extended_flags, quick_edit = 0x0080, 0x0040
    handle = kernel.GetStdHandle(-10)  # STD_INPUT_HANDLE
    mode = w.DWORD()
    changed = False
    if kernel.GetConsoleMode(handle, c.byref(mode)):
        changed = kernel.SetConsoleMode(handle, (mode.value | extended_flags) & ~quick_edit)
        if not changed:
            print("Could not disable console QuickEdit Mode.", file=sys.stderr)
    output_handle = kernel.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
    output_mode = w.DWORD()
    ansi_output = (
        sys.stdout.isatty()
        and kernel.GetConsoleMode(output_handle, c.byref(output_mode))
        and kernel.SetConsoleMode(output_handle, output_mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    )
    awake = kernel.SetThreadExecutionState(continuous | system_required)
    if not awake:
        print("Could not prevent idle sleep.", file=sys.stderr)
    try:
        yield bool(ansi_output)
    finally:
        if ansi_output:
            kernel.SetConsoleMode(output_handle, output_mode.value)
        if awake:
            kernel.SetThreadExecutionState(continuous)
        if changed:
            kernel.SetConsoleMode(handle, mode.value)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["backup", "serve"])
    args = parser.parse_args()
    settings = get_settings()
    if not (DEFAULT_FRONTEND_DIST_DIR / "index.html").is_file():
        parser.exit(1, "Missing frontend/dist/index.html. Build the frontend or extract the release.\n")
    if not settings.app_pin.strip():
        parser.exit(1, "Set APP_PIN in .env before starting Studio.\n")
    if not 1 <= settings.app_port <= 65535:
        parser.exit(1, "Set APP_PORT to a TCP port from 1 to 65535.\n")

    if args.action == "backup":
        asyncio.run(backup_before_start(settings))
        return

    import qrcode
    import uvicorn

    from backend.services.lan import lan_urls

    class StudioServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if not self.started:
                return
            if settings.app_host == "0.0.0.0":
                print(f"Studio on this computer: http://127.0.0.1:{settings.app_port}", flush=True)
            urls = lan_urls(settings.app_host, settings.app_port)
            if not urls:
                print("No LAN IPv4 available for phone access.", flush=True)
            for url in urls:
                print(f"Phone on the same local network: {url}", flush=True)
                qr = qrcode.QRCode()
                qr.add_data(url)
                qr.print_ascii(tty=has_terminal_colors, invert=sys.platform == "win32")
            sys.stdout.flush()

    with _desktop_console() as has_terminal_colors:
        server = StudioServer(uvicorn.Config(
            "backend.main:app", host=settings.app_host, port=settings.app_port,
        ))
        server.run()
        if not server.started:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
