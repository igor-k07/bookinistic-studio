"""Build the frontend and package the files needed by the desktop launchers."""

from __future__ import annotations

import argparse
import os
import stat
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent.parent
TOP_LEVEL = (
    ".env.example", ".python-version", "README.md", "alembic.ini",
    "pyproject.toml", "uv.lock", "start.command", "start.bat", "setup_windows.bat",
    "rotate_ozon_key.command", "rotate_ozon_key.bat",
)
FORBIDDEN = {"data", ".git", ".secret_key", "node_modules", "__pycache__", "tests"}
PRIVATE_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".db-journal"}


def _excluded(path: Path) -> bool:
    parts = [part.casefold() for part in path.parts]
    return (
        any(part in FORBIDDEN or (part.startswith(".env") and part != ".env.example") for part in parts)
        or path.suffix.casefold() in PRIVATE_SUFFIXES
    )


def package_release(root: Path, dist: Path, output: Path) -> None:
    """Archive runtime sources and a freshly built frontend using explicit roots."""
    if not (dist / "index.html").is_file():
        raise FileNotFoundError("Frontend build is missing index.html")

    candidates = [(root / name, Path(name), root) for name in TOP_LEVEL]
    backend = root / "backend"
    candidates.extend(
        (path, path.relative_to(root), root) for path in backend.rglob("*")
        if path.suffix in {".py", ".mako"}
    )
    candidates.extend(
        (path, path.relative_to(root), root) for path in (backend / "db" / "migrations").rglob("*.json")
    )
    candidates.extend(
        (path, Path("frontend", "dist") / path.relative_to(dist), dist)
        for path in dist.rglob("*")
        if path.is_file()
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="studio-archive-", dir=output.parent) as temp:
        draft = Path(temp) / "release.zip"
        with ZipFile(draft, "w", ZIP_DEFLATED) as archive:
            for source, name, allowed_root in sorted(candidates, key=lambda row: row[1].as_posix()):
                if _excluded(name):
                    continue
                # Reject links in the file or any directory leading to it.
                local = source.relative_to(allowed_root)
                if allowed_root.is_symlink() or source.resolve() != allowed_root / local:
                    raise ValueError(f"Release cannot include a linked file: {name}")
                if name.suffix.casefold() in {".bat", ".command"}:
                    data = source.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                    entry = ZipInfo.from_file(source, name.as_posix())
                    if name.suffix.casefold() == ".bat":
                        data = data.replace(b"\n", b"\r\n")
                    else:
                        entry.create_system = 3  # Store Unix permissions even when built on Windows.
                        entry.external_attr |= stat.S_IXUSR << 16
                    archive.writestr(entry, data, compress_type=ZIP_DEFLATED)
                else:
                    archive.write(source, name.as_posix())
        draft.replace(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "tmp" / "bookinistic-studio-windows.zip")
    args = parser.parse_args()
    frontend = ROOT / "frontend"
    npm = "npm.cmd" if os.name == "nt" else "npm"
    with TemporaryDirectory(prefix="studio-frontend-") as temp:
        dist = Path(temp).resolve() / "dist"
        subprocess.run([npm, "run", "build", "--", "--outDir", str(dist)], cwd=frontend, check=True)
        package_release(ROOT, dist, args.output.resolve())
    print(f"Release archive: {args.output.resolve()}")


if __name__ == "__main__":
    main()
