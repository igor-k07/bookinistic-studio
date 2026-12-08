"""Read and classify photo observations without database access or mutation."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from backend.services.ozon_client import OzonRow

from .types import nonempty_strings


def _is_ozon_cdn(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.hostname == "ir.ozone.ru" and bool(parts.path)
    except ValueError:
        return False


def _cdn_urls(primary: list[str], images: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(url for url in (*primary, *images) if _is_ozon_cdn(url)))


@dataclass(frozen=True)
class PhotoObservation:
    cdn_urls: tuple[str, ...]
    primary_url: str | None

    def classify(
        self, *, template_url: str | None, template_cdn_url: str | None,
    ) -> tuple[bool, str | None]:
        """Return photo readiness and a template CDN URL to save, if discovered."""
        if len(self.cdn_urls) >= 2:
            return True, None
        if (
            self.primary_url is not None
            and self.primary_url in self.cdn_urls
            and template_url
            and not _is_ozon_cdn(template_url)
            and not template_cdn_url
        ):
            return False, self.primary_url
        return False, None


def read_photo_observation(info: OzonRow) -> PhotoObservation | None:
    """Read a /v3/product/info/list row. None means preserve the previous observation."""
    primary = info.get("primary_image")
    images = info.get("images")
    for urls in (primary, images):
        if not isinstance(urls, list) or any(not isinstance(url, str) or not url.strip() for url in urls):
            return None
    return PhotoObservation(
        cdn_urls=_cdn_urls(primary, images),
        primary_url=primary[0] if primary else None,
    )


def attribute_photo_urls(details: OzonRow) -> tuple[str, ...]:
    """Get display URLs for a new card when only /v4/product/info/attributes has photos."""
    primary = details.get("primary_image")
    return _cdn_urls([primary] if isinstance(primary, str) else [], nonempty_strings(details.get("images")))
