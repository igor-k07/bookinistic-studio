"""Local photo ingestion, card membership, and the MVP publisher."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Literal, Protocol
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from backend.db.models import CategoryProfile, Item, ItemPhoto, OzonAccount, OzonListing, SkuHistory, utcnow
from backend.db.session import begin_immediate_if_sqlite, lock_for_write
from backend.heavy_cpu import run_heavy_cpu
from backend.services.isbn import read_book_barcodes, sync_photo_isbns
from backend.services.item_patch import (
    ItemConflictError,
    ItemNotFoundError,
    compute_photos_hash,
    reevaluate_item_soft_validations,
)
from backend.services.item_patch.storage import _has_active_ozon_flight, require_item_account
from backend.services.worker.queue import invalidate_recognition

register_heif_opener()

PhotoVariant = Literal["orig", "thumb", "ai"]
PublicationMode = Literal["create", "update", "restore_reset"]
_VARIANTS = {"orig": "local_path", "thumb": "thumb_path", "ai": "ai_path"}
logger = logging.getLogger(__name__)


class MediaError(Exception):
    """Invalid or conflicting photo operation."""


class InvalidPhotoError(MediaError):
    pass


class PhotoNotFoundError(MediaError):
    pass


class PhotoConflictError(MediaError):
    pass


class MediaPublisher(Protocol):
    def get_public_image_urls(
        self, item: Item, profile: CategoryProfile, mode: PublicationMode, *, listing: OzonListing,
    ) -> list[str] | None: ...


class TemplateUrlPublisher:
    def get_public_image_urls(
        self, item: Item, profile: CategoryProfile, mode: PublicationMode, *, listing: OzonListing,
    ) -> list[str] | None:
        """Return a template only for a new listing or an explicit archived-photo reset.

        None means omit images. An update of an existing product must independently
        fetch its current images from Ozon before submitting the update.
        """
        if listing.item_id != item.id:
            raise ValueError("Листинг принадлежит другой карточке")
        if mode == "create":
            if listing.ozon_product_id is not None or listing.last_task_id is not None:
                return None
        elif mode == "restore_reset":
            if listing.ozon_product_id is None or listing.restore_stage != "unarchived":
                return None
        else:
            return None

        template_url = (profile.template_image_url or "").strip()
        if not template_url:
            return None
        listing.last_pushed_template_url = template_url
        listing.last_pushed_template_cdn_url = None
        return [template_url]


@dataclass(frozen=True)
class _NormalizedPhoto:
    sha256: str
    taken_at: datetime | None
    barcodes: list[str]


def _managed_photo_dir(data_dir: Path, relative: Path) -> Path | None:
    if (
        len(relative.parts) != 3 or relative.parts[0] != "uploads"
        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", relative.parts[1])
    ):
        return None
    try:
        if str(UUID(relative.name)) != relative.name:
            return None
    except ValueError:
        return None
    directory = data_dir.resolve() / relative
    return directory if directory.resolve() == directory else None


def _remove_photo_files(directory: Path, marker: Path) -> None:
    """Keep the cleanup marker on failure (for example an open file on Windows)."""
    try:
        for variant in _VARIANTS:
            (directory / f"{variant}.jpg").unlink(missing_ok=True)
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
        marker.unlink(missing_ok=True)
    except OSError:
        logger.exception("Could not clean up local photo %s", directory.name)


def _mark_photo_write(data_dir: Path, relative: Path) -> Path:
    staging_root = data_dir / "tmp_uploads"
    staging_root.mkdir(parents=True, exist_ok=True)
    marker = staging_root / f"{uuid4()}.pending"
    marker.write_text(relative.as_posix(), encoding="utf-8")
    return marker


async def recover_staged_uploads(
    factory: async_sessionmaker[AsyncSession], data_dir: Path,
) -> None:
    """Remove interrupted staging files and reconcile final folders with committed rows."""
    staging = data_dir / "tmp_uploads"
    for path in staging.iterdir() if staging.is_dir() else ():
        if path.is_dir() and path.name.startswith("photo-"):
            await asyncio.to_thread(shutil.rmtree, path)
        elif path.suffix == ".pending":
            directory = _managed_photo_dir(data_dir, Path(path.read_text(encoding="utf-8")))
            if directory is not None:
                async with factory() as session:
                    photo = await session.get(ItemPhoto, directory.name)
                if photo is None:
                    await asyncio.to_thread(_remove_photo_files, directory, path)
                    continue
            path.unlink()


def _capture_time(image: Image.Image, timezone: ZoneInfo) -> datetime | None:
    exif = image.getexif()
    photo_exif = exif.get_ifd(0x8769)
    for date_tag, offset_tag in ((0x9003, 0x9011), (0x9004, 0x9012), (0x0132, 0x9010)):
        raw_date = photo_exif.get(date_tag) or exif.get(date_tag)
        if not isinstance(raw_date, str):
            continue
        try:
            taken_at = datetime.strptime(raw_date.strip("\x00 "), "%Y:%m:%d %H:%M:%S")
        except ValueError:
            continue
        offset = photo_exif.get(offset_tag) or exif.get(offset_tag)
        if isinstance(offset, str):
            try:
                capture_zone = datetime.strptime(offset.strip(), "%z").tzinfo
                return taken_at.replace(tzinfo=capture_zone).astimezone(UTC)
            except ValueError:
                pass
        return taken_at.replace(tzinfo=timezone).astimezone(UTC)
    return None


def _normalize_upload(stream: BinaryIO, staging: Path, timezone: ZoneInfo) -> _NormalizedPhoto:
    source = staging / "incoming"
    digest = hashlib.sha256()
    stream.seek(0)
    with source.open("xb") as target:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            target.write(chunk)

    normalized = staging / "normalized"
    normalized.mkdir()
    try:
        # Pillow detects the format from bytes, regardless of the multipart filename.
        with Image.open(source) as image:
            taken_at = _capture_time(image, timezone)
            # The HEIF opener applies container orientation and resets EXIF orientation to 1.
            with ImageOps.exif_transpose(image) as oriented:
                with oriented.convert("RGB") as rgb:
                    barcodes = read_book_barcodes(rgb)
                    rgb.save(normalized / "orig.jpg", quality=92)
                    for name, size in (("ai", 1600), ("thumb", 400)):
                        rgb.thumbnail((size, size), Image.Resampling.LANCZOS)
                        rgb.save(normalized / f"{name}.jpg", quality=88)
    except (Image.DecompressionBombError, EOFError, RuntimeError, SyntaxError, ValueError) as exc:
        raise InvalidPhotoError("Не удалось прочитать изображение") from exc
    except OSError as exc:
        if not isinstance(exc, UnidentifiedImageError) and exc.errno is not None:
            raise  # A filesystem error is different from a malformed photo.
        raise InvalidPhotoError("Не удалось декодировать изображение") from exc
    return _NormalizedPhoto(digest.hexdigest(), taken_at, barcodes)


async def _lock_items(session: AsyncSession, *item_ids: str) -> dict[str, Item]:
    # The same lock order is used when photos move in opposite directions.
    stmt = (
        select(Item).where(Item.id.in_(item_ids)).order_by(Item.id)
        .options(selectinload(Item.photos), selectinload(Item.listings),
                 selectinload(Item.book_details), selectinload(Item.isbns))
    )
    items = {item.id: item for item in (await lock_for_write(session, stmt)).scalars()}
    for item_id in item_ids:
        item = items.get(item_id)
        if item is None or item.deleted_at is not None:
            raise ItemNotFoundError(item_id)
        if await _has_active_ozon_flight(session, item):
            raise ItemConflictError(
                item_id=item.id, current_version=item.version, reason="ozon_in_flight",
            )
    return items


def _find_duplicate(photos: list[ItemPhoto], sha256: str | None) -> ItemPhoto | None:
    return next(
        (photo for photo in photos if sha256 and photo.sha256 == sha256 and photo.local_path),
        None,
    )


async def _require_photo_capacity(session: AsyncSession, item: Item) -> None:
    profile = await session.get(CategoryProfile, item.category_code)
    if profile is not None:
        limit = profile.max_photos_bundle if item.is_bundle else profile.max_photos_single
        if sum(photo.local_path is not None for photo in item.photos) >= limit:
            raise PhotoConflictError(f"Достигнут лимит фото для карточки ({limit})")


def _next_sort_order(photos: list[ItemPhoto]) -> int:
    return max((photo.sort_order for photo in photos), default=-1) + 1


async def _update_photo_state(
    session: AsyncSession, item: Item, before: list[ItemPhoto], after: list[ItemPhoto],
) -> None:
    ordered = sorted(after, key=lambda photo: (photo.sort_order, photo.id))
    cover = next((photo for photo in ordered if photo.is_cover), next(iter(ordered), None))
    for photo in ordered:
        photo.is_cover = photo is cover

    if any(p.barcode_isbns_json for p in [*before, *after]):
        history = list(await session.scalars(select(SkuHistory).where(SkuHistory.item_id == item.id)))
        sync_photo_isbns(session, item, ordered, history)

    if compute_photos_hash(before) != compute_photos_hash(after):
        await invalidate_recognition(
            session, item, reason="Состав фото изменился",
        )

    item.version += 1
    now = utcnow()
    item.updated_at = now
    item.shift_activity_at = now


async def ingest_photo(
    session: AsyncSession,
    data_dir: Path,
    *,
    item_id: str,
    stream: BinaryIO,
    timezone: ZoneInfo,
    expected_account_id: int | None = None,
) -> tuple[ItemPhoto, bool]:
    """Normalize once off-loop, then publish the files and DB row as a short write."""
    # Auth uses the same session. Release its read transaction before CPU work.
    await session.rollback()
    staging_root = data_dir / "tmp_uploads"
    staging_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="photo-", dir=staging_root) as staging_name:
        staging = Path(staging_name)
        normalized = await run_heavy_cpu(_normalize_upload, stream, staging, timezone)
        item = (await _lock_items(session, item_id))[item_id]
        require_item_account(item, expected_account_id)
        existing = _find_duplicate(item.photos, normalized.sha256)
        if existing is not None:
            await session.commit()
            return existing, False

        await _require_photo_capacity(session, item)
        photo_id = str(uuid4())
        relative = Path("uploads") / datetime.now(timezone).strftime("%Y-%m") / photo_id
        photo = ItemPhoto(
            id=photo_id, item_id=item.id, photo_role="raw_source", sha256=normalized.sha256,
            local_path=(relative / "orig.jpg").as_posix(),
            barcode_isbns_json=normalized.barcodes,
            thumb_path=(relative / "thumb.jpg").as_posix(),
            ai_path=(relative / "ai.jpg").as_posix(),
            sort_order=_next_sort_order(item.photos), taken_at=normalized.taken_at, is_cover=False,
        )
        session.add(photo)
        await _update_photo_state(session, item, list(item.photos), [*item.photos, photo])
        await session.flush()

        destination = _managed_photo_dir(data_dir, relative)
        if destination is None:
            raise RuntimeError("Некорректный каталог хранения фото")
        destination.parent.mkdir(parents=True, exist_ok=True)
        marker = _mark_photo_write(data_dir, relative)
        (staging / "normalized").rename(destination)
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            if await session.get(ItemPhoto, photo_id) is None:
                _remove_photo_files(destination, marker)
            raise
        marker.unlink(missing_ok=True)
        return photo, True


async def _lock_photo_context(
    session: AsyncSession, photo_id: str, target_item_id: str | None = None,
) -> tuple[ItemPhoto, dict[str, Item]]:
    await begin_immediate_if_sqlite(session)
    source_item_id = await session.scalar(select(ItemPhoto.item_id).where(ItemPhoto.id == photo_id))
    if source_item_id is None:
        raise PhotoNotFoundError("Фото не найдено")
    ids = (source_item_id,) if target_item_id is None else (source_item_id, target_item_id)
    items = await _lock_items(session, *ids)
    photo = (await lock_for_write(
        session, select(ItemPhoto).where(ItemPhoto.id == photo_id),
    )).scalar_one_or_none()
    if photo is None:
        raise PhotoNotFoundError("Фото не найдено")
    if photo.item_id != source_item_id:
        raise PhotoConflictError("Фото уже перенесли в другую карточку. Повторите запрос")
    if not photo.local_path:
        raise PhotoConflictError("Операция доступна для локальных фото")
    return photo, items


def _require_photo_source(photo: ItemPhoto, expected_item_id: str | None) -> None:
    if expected_item_id is not None and photo.item_id != expected_item_id:
        raise PhotoConflictError("Фото уже перенесли в другую карточку")


async def move_photo(
    session: AsyncSession, photo_id: str, target_item_id: str, *,
    expected_item_id: str | None = None, expected_account_id: int | None = None,
    create_for_user: int | None = None,
) -> ItemPhoto:
    await begin_immediate_if_sqlite(session)
    target_exists = create_for_user is None or await session.get(Item, target_item_id) is not None
    photo, items = await _lock_photo_context(session, photo_id, target_item_id if target_exists else None)
    source = items[photo.item_id]
    require_item_account(source, expected_account_id)
    if expected_item_id is not None and source.id != expected_item_id and source.id != target_item_id:
        _require_photo_source(photo, expected_item_id)

    if not target_exists:
        account = await session.get(OzonAccount, expected_account_id) if expected_account_id is not None else None
        profile = await session.get(CategoryProfile, source.category_code)
        if account is None or profile is None:
            raise PhotoConflictError("Не удалось определить кабинет или категорию новой карточки")
        now = utcnow()
        target = Item(
            id=target_item_id, category_code=source.category_code,
            created_by=create_for_user, photos=[], book_details=None, isbns=[],
            listings=[OzonListing(account_id=account.id, ozon_status="draft")],
            shift_activity_at=now, created_at=now, updated_at=now,
        )
        session.add(target)
        await session.flush()
        reevaluate_item_soft_validations(target, profile, account)
    else:
        target = items[target_item_id]
        require_item_account(target, expected_account_id)
        if create_for_user is not None and (target.created_by != create_for_user or source.id != target.id):
            raise PhotoConflictError("Идентификатор новой карточки уже используется")

    if expected_account_id is not None and not any(
        listing.account_id == expected_account_id
        and listing.ozon_status == "draft"
        and listing.ozon_product_id is None
        for listing in target.listings
    ):
        raise PhotoConflictError("Фото можно перенести только в черновик")

    if source.id != target.id:
        if _find_duplicate(target.photos, photo.sha256):
            raise PhotoConflictError("Такое фото уже есть в карточке назначения")
        await _require_photo_capacity(session, target)
        source_before, target_before = list(source.photos), list(target.photos)
        photo.item_id = target.id
        photo.sort_order = _next_sort_order(target_before)
        photo.is_cover = False
        await _update_photo_state(
            session, source, source_before, [p for p in source_before if p.id != photo.id],
        )
        await _update_photo_state(session, target, target_before, [*target_before, photo])
    await session.commit()
    return photo


async def set_cover_photo(
    session: AsyncSession, photo_id: str, *,
    expected_item_id: str | None = None, expected_account_id: int | None = None,
) -> ItemPhoto:
    photo, items = await _lock_photo_context(session, photo_id)
    _require_photo_source(photo, expected_item_id)
    item = items[photo.item_id]
    require_item_account(item, expected_account_id)
    if not photo.is_cover:
        for entry in item.photos:
            entry.is_cover = entry.id == photo.id
        item.version += 1
        now = utcnow()
        item.updated_at = now
        item.shift_activity_at = now
    await session.commit()
    return photo


def resolve_photo_file(data_dir: Path, photo: ItemPhoto, variant: PhotoVariant) -> Path | None:
    raw_path = getattr(photo, _VARIANTS[variant])
    if not raw_path:
        return None
    relative = Path(raw_path)
    if relative.parent.name != photo.id or relative.name != f"{variant}.jpg":
        return None
    directory = _managed_photo_dir(data_dir, relative.parent)
    if directory is None:
        return None
    path = directory / relative.name
    return path if path.resolve() == path else None


async def delete_photo(
    session: AsyncSession, data_dir: Path, photo_id: str, *,
    expected_item_id: str | None = None, expected_account_id: int | None = None,
) -> None:
    photo, items = await _lock_photo_context(session, photo_id)
    _require_photo_source(photo, expected_item_id)
    item = items[photo.item_id]
    require_item_account(item, expected_account_id)
    path = resolve_photo_file(data_dir, photo, "orig")
    await _update_photo_state(
        session, item, list(item.photos), [entry for entry in item.photos if entry.id != photo.id],
    )
    await session.delete(photo)
    await session.flush()
    marker = _mark_photo_write(data_dir, path.parent.relative_to(data_dir.resolve())) if path else None
    await session.commit()

    if path is not None and marker is not None:
        await asyncio.to_thread(_remove_photo_files, path.parent, marker)
