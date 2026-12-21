"""One recognition job: collect edition references, ask Vision once, merge under the item lock."""

import base64
import json
from collections.abc import Collection
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from backend.book_year import normalize_book_year
from backend.db.models import (
    BackgroundJob, CategoryProfile, Item, ItemRawSnapshot, OzonAccount, OzonCategoryAttribute,
    OzonDictionaryCache, utcnow,
)
from backend.heavy_cpu import run_heavy_cpu
from backend.services.ai_adapter import AiAdapter, RecognitionResult
from backend.services.isbn import (
    book_code, checksum_warning, isbn_forms, isbn_identity, photo_barcode_codes, reconcile_barcode_isbns,
)
from backend.services.isbn_lookup import (
    BOOK_FIELDS, PERSON_FIELDS, Lookup, book_facts, external_lookup, local_lookup, names,
)
from backend.services.item_patch import apply_worker_fields, compute_photos_hash
from backend.services.item_patch.storage import _load_item_context_for_write, _read_current_field_value
from backend.services.media import resolve_photo_file
from backend.services.ozon_client import OzonClient, OzonResponseError
from backend.services.ozon_sync.dictionaries import refresh_directions
from backend.services.worker import JobCancelledError, JobExecutionContext

RecognitionMode = Literal["keep_manual", "reset_texts", "annotation"]
# Only descriptive, non-complex category attributes can be proposed as names. IDs come from §6.1.
_MEDIA_IDS = {
    "MG": {22405, 22440, 22443},
    "VN": {102, 74, 9281, 9277, 9298, 9300, 20688, 22958},
    "CS": {102, 74, 9281, 9277, 9298, 9300, 4311, 107, 127, 10282, 10096},
    "CD": {102, 74, 9281, 9277, 9298, 9300, 4311, 107, 127},
}
_FIELD_NAMES = {"authors": "authors_json", "translators": "translators_json",
                "illustrators": "illustrators_json", "pages_breakdown": "pages_breakdown_json"}


def primary_code(item: Item) -> str | None:
    book = item.book_details
    return (book_code(book.isbn_clean) or book_code(book.isbn_formatted)) if book else None


def lookup_code(item: Item, photos_hash: str, snapshot: ItemRawSnapshot | None) -> str | None:
    """OCR from a removed photograph is not evidence for the next physical copy."""
    code = primary_code(item)
    primary = next((row for row in item.isbns if row.is_primary), None)
    if primary and primary.source == "ocr" and (not photos_hash or not snapshot or snapshot.last_ai_photos_hash != photos_hash):
        barcodes = photo_barcode_codes(item.photos)
        return barcodes.get(isbn_identity(primary.isbn_clean)) or next(iter(barcodes.values()), None)
    return code or next(iter(photo_barcode_codes(item.photos).values()), None)


async def _directions(ctx: JobExecutionContext, category_id: int, type_id: int, account: OzonAccount) -> list[str]:
    cache = OzonDictionaryCache
    async with ctx.session_factory() as session:
        attribute = await session.get(OzonCategoryAttribute, (category_id, type_id, 23273))
        ids = attribute.prompt_value_ids_json if attribute else None
        if ids:
            cached = list(await session.scalars(select(cache.value_text).where(
                cache.ozon_category_id == category_id, cache.ozon_type_id == type_id,
                cache.attribute_id == 23273, cache.dictionary_value_id.in_(ids),
            ).order_by(cache.dictionary_value_id)))
            if len(cached) == len(ids):
                return cached
    async with OzonClient.for_account(account, ctx.settings) as client:
        values = await refresh_directions(ctx, client, category_id, type_id)
    if not values:
        raise OzonResponseError("Ozon вернул пустой справочник 23273")
    return [value.text for value in values.values()]


async def _lookup(ctx: JobExecutionContext, code: str | None) -> Lookup:
    forms = isbn_forms(code)
    if not forms:
        return Lookup(warnings=[checksum_warning(code)] if code else [])
    async with ctx.session_factory() as session:
        references = await local_lookup(session, ctx.item_id, forms)
    external = await external_lookup(forms[0], google_api_key=ctx.settings.google_books_api_key)
    return Lookup(references + external.references, external.warnings)


def _inline_images(paths: list[Path]) -> list[str]:
    return ["data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode("ascii") for path in paths]


def _photo_fields(result: RecognitionResult, category: str, allowed_media: Collection[int],
                  directions: Collection[str]) -> dict[str, Any]:
    fields = {}
    for key, value in result.attributes.model_dump(exclude={"media_attributes"}).items():
        name = _FIELD_NAMES.get(key, key)
        if name != "base_title" and category not in {"BK", "MG"}:
            continue
        if key == "year":
            value = normalize_book_year(value)
        if key == "genre" and directions and value not in directions:
            continue
        if key in {"pages", "print_run"} and value is not None and not 0 < value <= 2**31 - 1:
            continue
        if key == "pages_breakdown" and (any(n <= 0 for n in value) or sum(value) > 2**31 - 1):
            continue
        if key in {"authors", "translators", "illustrators"}:
            value = names(value)
        if isinstance(value, str):
            value = value.strip()
            limit = {"binding": 128, "language": 128, "age_restriction": 32}.get(key)
            if limit and len(value) > limit:
                continue
        if value not in (None, "", []):
            fields[name] = value
    for attribute in result.attributes.media_attributes:
        if attribute.attribute_id in allowed_media and (values := names(attribute.values)):
            fields[f"extra_attributes_json.{attribute.attribute_id}"] = [{"value": v} for v in values]
    if defects := names(result.suggested_defects):
        fields["defect_chips_json"] = defects
    return fields


def _merge_references(item: Item, lookup: Lookup, fields: dict, meta: dict, reset_fields: set[str]) -> None:
    """Run after taking the item lock. Catalogs fill gaps and record competing evidence."""
    for ref in lookup.references:
        for name, value in ref.fields.items():
            if name != "base_title" and (item.category_code not in {"BK", "MG"} or name not in BOOK_FIELDS):
                continue
            current = fields.get(name)
            if current is None and name not in reset_fields:
                current = _read_current_field_value(item, item.book_details, name)
            if name in PERSON_FIELDS:
                current = names(current)
            if current in (None, "", []):
                fields[name] = value
                meta.setdefault(name, {})["source"] = ref.source
            elif current != value:
                meta.setdefault(name, {}).setdefault("catalog_conflicts", []).append({
                    "source": ref.source, "value": value,
                })


def _remove_previous_ocr(item: Item) -> None:
    for row in list(item.isbns):
        if row.source != "ocr":
            continue
        if row.is_primary and {"isbn_clean", "isbn_formatted"} & set(item.manual_locks_json):
            continue
        if row.is_primary and item.book_details:
            item.book_details.isbn_clean = item.book_details.isbn_formatted = None
        item.isbns.remove(row)
    if item.book_details and not item.book_details.isbn_clean:
        barcode = next((row for row in item.isbns if row.source == "barcode"), None)
        if barcode:
            barcode.is_primary = True
            item.book_details.isbn_clean = barcode.isbn_clean
            item.book_details.isbn_formatted = barcode.isbn_formatted


def _prepare_rerecognition(
    item: Item, mode: RecognitionMode, payload: dict, allowed_media: Collection[int],
    evidence_fields: set[str], lookup: Lookup, *, previous_photos_hash: str | None,
) -> set[str]:
    """Release eligible text fields only inside the successful result transaction."""
    photos_hash = payload.get("photos_hash", "")
    same_photos = bool(photos_hash and photos_hash == previous_photos_hash)
    metadata = dict(item.field_meta_json)
    eligible = BOOK_FIELDS | {"base_title", "title", "annotation_plot", "annotation_final",
                              "defect_chips_json", "defect_notes", "has_defect", "pages_breakdown_json"}
    eligible.update(f"extra_attributes_json.{attr_id}" for attr_id in allowed_media)
    clear = set()
    for key in eligible:
        meta = dict(metadata.get(key) or {})
        meta.pop("catalog_conflicts", None)
        if key in metadata:
            metadata[key] = meta
        source = meta.get("source")
        if source == "photo":
            # Backfill older metadata before updating the snapshot, even during a catalog outage.
            photo_source_hash = meta.setdefault("photo_source_hash", previous_photos_hash)
            if mode == "keep_manual" and same_photos and photo_source_hash == photos_hash:
                continue
        if meta.get("human_version", 0) > payload.get("base_version", item.version):
            continue
        if mode == "reset_texts":
            clear.add(key)
        elif key not in item.manual_locks_json and source in {"photo", "llm", "local", "Google Books", "OpenLibrary"}:
            clear.add(key)
    item.field_meta_json = metadata
    if lookup.warnings:
        # Only replace fields backed by fresh evidence when a catalog is unavailable.
        for reference in lookup.references:
            evidence_fields.update(reference.fields)
        clear.intersection_update(evidence_fields)
    if mode == "reset_texts":
        item.manual_locks_json = sorted(set(item.manual_locks_json) - clear)
    return clear


async def recognize_item(ctx: JobExecutionContext) -> None:
    mode = ctx.payload.get("mode", "keep_manual")
    photos_hash = ctx.payload.get("photos_hash", "")
    async with ctx.session_factory() as session:
        item = await session.scalar(select(Item).where(Item.id == ctx.item_id).options(
            selectinload(Item.isbns), selectinload(Item.book_details), selectinload(Item.photos),
            selectinload(Item.listings), selectinload(Item.raw_snapshot),
        ))
        if not item or item.deleted_at or compute_photos_hash(item.photos) != photos_hash:
            raise JobCancelledError("Состав карточки изменился")
        profile = await session.get(CategoryProfile, item.category_code)
        account = await session.get(OzonAccount, ctx.account_id)
        if not profile or not account:
            raise ValueError("Не найден кабинет или профиль категории")
        overrides = (account.profile_overrides_json or {}).get(item.category_code, {})
        listing = next((listing for listing in item.listings if listing.account_id == ctx.account_id), None)
        if listing and listing.ozon_category_id and listing.ozon_type_id:
            pair = (listing.ozon_category_id, listing.ozon_type_id)
        else:
            pair = (overrides.get("ozon_category_id", profile.ozon_category_id),
                    overrides.get("ozon_type_id", profile.ozon_type_id))
        has_pair = bool(pair[0] and pair[1])
        needs_directions = item.category_code == "BK" or (
            item.category_code == "MG" and has_pair
            and await session.get(OzonCategoryAttribute, (*pair, 23273)) is not None
        )
        media_ids = _MEDIA_IDS.get(item.category_code, set())
        allowed_media = (
            dict((await session.execute(select(
                OzonCategoryAttribute.attribute_id, OzonCategoryAttribute.name,
            ).where(OzonCategoryAttribute.ozon_category_id == pair[0], OzonCategoryAttribute.ozon_type_id == pair[1],
                    OzonCategoryAttribute.attribute_id.in_(media_ids)))).all())
            if has_pair and media_ids else {}
        )
        facts = book_facts(item)
        if mode == "annotation":
            facts["атрибуты"] = {name: item.extra_attributes_json[str(attr_id)] for attr_id, name in allowed_media.items()
                                if str(attr_id) in item.extra_attributes_json}
            defects = list(item.defect_chips_json) if item.has_defect else []
            if item.has_defect and (notes := (item.defect_notes or "").strip()):
                defects.append(notes)
            facts["дефекты"] = defects
        if item.annotation_plot:
            facts["annotation_plot"] = item.annotation_plot
        snapshot = item.raw_snapshot
        code = lookup_code(item, photos_hash, snapshot)
        profile_rules = {k: overrides.get(k, getattr(profile, k)) for k in (
            "field_rules_json", "bundle_prompt_template", "defect_chips_json", "title_rules_json",
        )}
    annotation = mode == "annotation"
    paths = []
    if not annotation:
        photos = sorted((p for p in item.photos if p.local_path), key=lambda p: (p.sort_order, p.id))
        for photo in photos[:profile.max_photos_bundle if item.is_bundle else profile.max_photos_single]:
            path = resolve_photo_file(ctx.settings.resolved_data_dir, photo, "ai")
            if path is None:
                raise ValueError("Не удалось открыть AI-копию фотографии")
            paths.append(path)
    lookup = Lookup() if annotation else await _lookup(ctx, code)
    needs_ai = annotation or bool(paths or lookup.references)
    directions = []
    if needs_ai and not annotation and needs_directions:
        directions = await _directions(ctx, *pair, account)
    images = await run_heavy_cpu(_inline_images, paths) if paths else []
    if await ctx.is_cancelled():
        raise JobCancelledError("Распознавание отменено")
    if mode == "reset_texts" and not needs_ai:
        raise ValueError("Для сброса текстов нужны фото или найденные по ISBN сведения")
    result: RecognitionResult | None = None
    if needs_ai:
        context = {
            "категория": item.category_code, "комплект": item.bundle_count if item.is_bundle else None,
            "ISBN": code, "правила": profile_rules, "23273": directions,
            "доступные атрибуты носителя или журнала": allowed_media,
            "справка": lookup.as_json(), "карточка": facts if annotation else {},
        }
        if annotation and snapshot and (snapshot.isbn_raw_json or {}).get("isbn") == code:
            context["справка"] = snapshot.isbn_raw_json
        prompt = (
            "Извлекай attributes, text_isbns и suggested_defects только из видимых сведений на фото. "
            "Справка из каталогов служит только контекстом для annotation_plot. Перескажи своими словами. "
            "Не додумывай сюжет, не перечисляй ISBN в аннотации. Никогда не предлагай price, вес или размеры. "
            "Для сборника можно предложить «Коллектив авторов», для комплекта составь общую аннотацию. "
            "Для книги выбирай genre из 23273; для MG/VN/CS/CD заполняй media_attributes только из списка "
            "доступных атрибутов, значениями служат имена. В warnings перечисли сомнения и проблемы фото. "
            + ("Пересобери только annotation_plot по фактам карточки и справке." if annotation else "")
            + "\n" + json.dumps(context, ensure_ascii=False)
        )
        result = await AiAdapter(ctx.session_factory, ctx.settings).recognize(prompt, images, item_id=item.id)
    photo_fields = _photo_fields(result, item.category_code, allowed_media, directions) if result and images else {}
    codes = list(dict.fromkeys(c for raw in result.text_isbns if (c := book_code(raw)))) if result and images else []
    if not code and codes:
        code = next((c for c in codes if isbn_forms(c)), codes[0])
        lookup = await _lookup(ctx, code)
    warnings = list(dict.fromkeys([*lookup.warnings, *(result.warnings if result else []),
                                   *(checksum_warning(c) for c in codes if not isbn_forms(c))]))
    if result and (plot := (result.annotation_plot or "").strip()):
        photo_fields["annotation_plot"] = plot

    async with ctx.session_factory.begin() as session:
        fresh, _, _, _ = await _load_item_context_for_write(session, item.id)
        if fresh is None or fresh.deleted_at:
            raise JobCancelledError("Карточка удалена")
        raw = await session.get(ItemRawSnapshot, fresh.id)
        fields: dict[str, Any] = dict(photo_fields)
        source_meta = {"source": "photo", "photo_source_hash": photos_hash} if images else {"source": "llm"}
        meta = {key: dict(source_meta) for key in fields}
        reset_fields = set()
        if not annotation:
            reset_fields = _prepare_rerecognition(
                fresh, mode, ctx.payload, allowed_media, set(fields), lookup,
                previous_photos_hash=raw.last_ai_photos_hash if raw else None,
            )
            # Older drafts can still have OCR rows for ISBNs now backed by local barcodes.
            if barcodes := photo_barcode_codes(fresh.photos):
                reconcile_barcode_isbns(session, fresh, barcodes)
            if raw and raw.last_ai_photos_hash != photos_hash:
                _remove_previous_ocr(fresh)
            # apply_worker_fields reloads with populate_existing under the same lock.
            await session.flush()
            _merge_references(fresh, lookup, fields, meta, reset_fields)
        for key in reset_fields - fields.keys():
            if _read_current_field_value(fresh, fresh.book_details, key) not in (None, "", [], False):
                fields[key] = {"defect_chips_json": [], "has_defect": False}.get(key)
        if "has_defect" in fields and "has_defect" in reset_fields:
            fields["has_defect"] = bool(fields.get("defect_chips_json", fresh.defect_chips_json)
                                        or fields.get("defect_notes", fresh.defect_notes))
        # Rebuild derived text from fresh inputs and the profile after releasing old text locks.
        if reset_fields:
            fields.pop("annotation_final", None)
            if "annotation_plot" in reset_fields:
                fields.setdefault("annotation_plot", None)
        meta["recognition"] = {"status": "yellow" if warnings else "green", "warnings": warnings}
        if not annotation:
            meta["recognition"]["matches"] = [{"item_id": r.local_item_id, "banner": r.banner}
                                              for r in lookup.references if r.local_item_id]
        merged = await apply_worker_fields(
            session, fresh.id, worker_fields=fields, field_meta_updates=meta,
            recognized_isbns=[(isbn_identity(c), c, "ocr") for c in codes],
            recognition_job_id=ctx.job_id, rebuild_annotation=annotation, next_workflow_status="review", commit=False,
        )
        if not merged.applied:
            raise JobCancelledError("Результат устарел")
        if raw is None:
            raw = ItemRawSnapshot(item_id=fresh.id)
            session.add(raw)
        if not annotation:
            raw.ai_raw_json = result.model_dump() if result else None
            raw.isbn_raw_json = {"isbn": code, "references": lookup.as_json()}
            raw.last_ai_photos_hash = photos_hash
        raw.ai_warnings_json = warnings
        # Commit results and terminal job state together, including across restart.
        job = await session.get(BackgroundJob, ctx.job_id)
        job.status = "done"
        job.finished_at = utcnow()
