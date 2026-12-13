"""Phone connection links for signed-in staff."""

from __future__ import annotations

from base64 import b64encode
from io import BytesIO

import qrcode
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from backend.api.auth import require_same_origin, require_user
from backend.services.lan import lan_urls

router = APIRouter(tags=["system"], dependencies=[Depends(require_user), Depends(require_same_origin)])


class LanConnection(BaseModel):
    url: str
    qr_png_base64: str


def connection_urls(request: Request) -> list[str]:
    settings = request.app.state.settings
    return lan_urls(settings.app_host, settings.app_port)


@router.get("/api/lan", response_model=list[LanConnection])
def get_lan_connections(
    response: Response,
    urls: list[str] = Depends(connection_urls),
) -> list[LanConnection]:
    response.headers["Cache-Control"] = "no-store"
    connections = []
    for url in urls:
        with BytesIO() as image:
            qrcode.make(url).save(image, format="PNG")
            connections.append(
                LanConnection(url=url, qr_png_base64=b64encode(image.getvalue()).decode("ascii"))
            )
    return connections
