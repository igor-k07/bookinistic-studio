"""FastAPI entry point and strict SPA static file serving."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.routing import Match
from starlette.types import Scope

from backend.config import DEFAULT_FRONTEND_DIST_DIR, Settings, get_settings

APP_NAME = "bookinistic-studio"
APP_VERSION = "0.1.0"

INDEX_CACHE_CONTROL = "no-cache, no-store, must-revalidate"
ASSETS_CACHE_CONTROL = "public, max-age=31536000, immutable"
RESERVED_PREFIXES = ("api", "media")


class HealthResponse(BaseModel):
    """Health check response payload."""

    status: Literal["ok"] = "ok"
    app: str = APP_NAME
    version: str = APP_VERSION
    timezone: str
    frontend_built: bool


def _is_reserved_path(full_path: str) -> bool:
    """Return True if path belongs to /api/* or /media/*."""
    normalized = full_path.lstrip("/")
    for prefix in RESERVED_PREFIXES:
        if normalized == prefix or normalized.startswith(f"{prefix}/"):
            return True
    return False


class _SpaFallbackRoute(APIRoute):
    """Catch-all SPA route that never matches reserved /api/* or /media/* paths.

    Excluding reserved prefixes at match time guarantees that unknown /api/* and
    /media/* routes return 404 Not Found for every HTTP method (including POST,
    PATCH, DELETE) rather than 405 Method Not Allowed, while existing endpoints
    still return 405 on unsupported methods.
    """

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if scope["type"] == "http" and _is_reserved_path(scope.get("path", "")):
            return Match.NONE, {}
        return super().matches(scope)


def _is_assets_path(full_path: str) -> bool:
    """Return True if path belongs to /assets/*."""
    normalized = full_path.lstrip("/")
    return normalized == "assets" or normalized.startswith("assets/")


def _safe_resolve_dist_file(dist_root: Path, full_path: str) -> Path | None:
    """Resolve a path inside dist_root, rejecting traversal attempts.

    Returns None when the path contains invalid characters, traversal segments,
    or resolves outside dist_root (including via symlinks).
    """
    if "\x00" in full_path or "\\" in full_path:
        return None

    rel = full_path.lstrip("/")
    if not rel:
        return dist_root / "index.html"

    parts = Path(rel).parts
    if any(part == ".." for part in parts):
        return None

    candidate = (dist_root / rel).resolve()
    if not candidate.is_relative_to(dist_root):
        return None

    return candidate


def create_app(
    *,
    settings: Settings | None = None,
    frontend_dist_dir: Path | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    app_settings = settings or get_settings()
    dist_dir = (frontend_dist_dir or DEFAULT_FRONTEND_DIST_DIR).resolve()

    application = FastAPI(
        title="Букинистика / Ozon Studio",
        version=APP_VERSION,
        description="Локальный ассистент оцифровки и выгрузки букинистики на Ozon",
    )
    application.state.settings = app_settings
    application.state.frontend_dist_dir = dist_dir

    @application.get("/api/health", response_model=HealthResponse, tags=["system"])
    async def health_check() -> HealthResponse:
        index_path = dist_dir / "index.html"
        return HealthResponse(
            status="ok",
            app=APP_NAME,
            version=APP_VERSION,
            timezone=app_settings.app_timezone,
            frontend_built=index_path.is_file(),
        )

    spa_router = APIRouter(route_class=_SpaFallbackRoute)

    @spa_router.api_route(
        "/{full_path:path}",
        methods=["GET", "HEAD"],
        include_in_schema=False,
    )
    async def serve_spa(full_path: str) -> FileResponse:
        if _is_reserved_path(full_path):
            raise HTTPException(status_code=404, detail="Not Found")

        index_file = (dist_dir / "index.html").resolve()
        if not index_file.is_relative_to(dist_dir) or not index_file.is_file():
            raise HTTPException(
                status_code=404,
                detail="Frontend build not found. Run 'cd frontend && npm run build'.",
            )

        candidate = _safe_resolve_dist_file(dist_dir, full_path)
        if candidate is None:
            raise HTTPException(status_code=404, detail="Not Found")

        if candidate == index_file:
            return FileResponse(
                index_file,
                headers={"Cache-Control": INDEX_CACHE_CONTROL},
            )

        if candidate.is_file():
            headers: dict[str, str] = {}
            if _is_assets_path(full_path):
                headers["Cache-Control"] = ASSETS_CACHE_CONTROL
            return FileResponse(candidate, headers=headers)

        if _is_assets_path(full_path):
            raise HTTPException(status_code=404, detail="Not Found")

        return FileResponse(
            index_file,
            headers={"Cache-Control": INDEX_CACHE_CONTROL},
        )

    application.include_router(spa_router)

    return application


app = create_app()

