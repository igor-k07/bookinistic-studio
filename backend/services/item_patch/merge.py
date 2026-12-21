"""Human field-level `PATCH` and background worker merge orchestrators."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import BackgroundJob, BookDetails, CategoryProfile, Item, ItemIsbn, utcnow
from backend.db.search import clean_isbn_query, compose_item_search_text
from backend.db.session import lock_for_write
from backend.services.item_patch.errors import (
    InvalidPatchFieldError,
    ItemConflictError,
    ItemDeletedError,
    ItemNotFoundError,
    PriceForbiddenForWorkerError,
)
from backend.services.item_patch.storage import (
    _has_active_ozon_flight,
    _load_item_context_for_write,
    _read_current_field_value,
    _sync_primary_isbn,
    _write_field_value,
    require_item_account,
)
from backend.services.item_patch.types import (
    AI_PHYSICAL_PROTECTED_FIELDS,
    ALL_DIRECT_EDITABLE_FIELDS,
    NON_LOCKABLE_CONTROL_FIELDS,
    PatchResult,
    WorkerMergeResult,
)
from backend.services.item_patch.validation import (
    _apply_profile_soft_validations,
    _is_cleared_value,
    _resolve_effective_profile_settings,
    _validate_and_expand_fields,
    _yellow_warning_signature,
    calculate_old_price,
    compute_photos_hash,
)
from backend.services.isbn import book_code, checksum_warning, isbn_forms, isbn_identity
from backend.services.isbn_lookup import PERSON_FIELDS, names
from backend.services.worker.queue import invalidate_recognition
from backend.services.templates import (
    effective_text_profile,
    invalidate_dictionaries,
    ozon_title,
    rebuild_item_texts,
)


def _validate_patch_inputs(
    item: Item,
    dirty_fields: Mapping[str, Any],
    unlock_fields: Sequence[str],
) -> tuple[dict[str, Any], bool]:
    """Validate and expand human `PATCH` fields, `unlock_fields`, and category-change rules."""
    expanded_dirty = _validate_and_expand_fields(
        dirty_fields,
        item.extra_attributes_json or {},
        allow_control_fields=True,
    )
    for uf in unlock_fields:
        if not uf.startswith("extra_attributes_json.") and uf not in ALL_DIRECT_EDITABLE_FIELDS:
            raise InvalidPatchFieldError(uf)

    old_category_code = item.category_code
    category_changing = (
        "category_code" in expanded_dirty
        and expanded_dirty["category_code"] != old_category_code
    )
    if category_changing:
        new_cat_code = expanded_dirty["category_code"]
        if not isinstance(new_cat_code, str) or not new_cat_code.strip():
            raise InvalidPatchFieldError("category_code")
        if any(
            lst.ozon_product_id is not None
            or lst.last_task_id is not None
            or lst.ozon_status in {"active", "archived", "processing"}
            for lst in item.listings
        ):
            raise InvalidPatchFieldError("category_code")
        for key in ("subtype", "edition_epoch"):
            if key in (item.extra_attributes_json or {}):
                expanded_dirty.setdefault(f"extra_attributes_json.{key}", None)

    return expanded_dirty, category_changing


def _check_human_field_conflicts(
    item: Item,
    current_meta: Mapping[str, Any],
    expanded_dirty: Mapping[str, Any],
    *,
    base_version: int,
    client_id: str | None,
) -> None:
    """Detect genuine human-vs-human collisions on overlapping fields and raise `ItemConflictError`."""
    conflicting: list[str] = []
    for fname, incoming_val in expanded_dirty.items():
        fmeta = current_meta.get(fname)
        last_human_ver = (
            int(fmeta.get("human_version") or 0)
            if isinstance(fmeta, Mapping)
            else 0
        )
        if last_human_ver > base_version:
            cur_val = _read_current_field_value(item, item.book_details, fname)
            last_client = (
                fmeta.get("client_id") if isinstance(fmeta, Mapping) else None
            )
            same_client = (
                client_id is not None
                and last_client is not None
                and client_id == last_client
            )
            if not same_client and cur_val != incoming_val:
                conflicting.append(fname)

    if conflicting:
        raise ItemConflictError(
            item_id=item.id,
            base_version=base_version,
            current_version=item.version,
            reason="field_conflict",
            conflicting_fields=conflicting,
        )


def _apply_human_dirty_fields(
    session: AsyncSession,
    item: Item,
    bd_holder: list[BookDetails | None],
    expanded_dirty: Mapping[str, Any],
    unlock_fields: Sequence[str],
    manual_locks: set[str],
    current_meta: dict[str, Any],
    *,
    next_version: int,
    client_id: str | None,
) -> list[str]:
    """Write human dirty fields, update `manual_locks` / `field_meta`, and sync derived fields."""
    applied_fields: list[str] = []

    for fname, val in expanded_dirty.items():
        _write_field_value(item, bd_holder, session, fname, val)
        applied_fields.append(fname)

        if fname not in NON_LOCKABLE_CONTROL_FIELDS:
            if _is_cleared_value(fname, val):
                manual_locks.discard(fname)
            else:
                manual_locks.add(fname)

        fmeta = dict(current_meta.get(fname) or {})
        if fname == "annotation_plot":
            fmeta.pop("legacy_ozon_annotation", None)
        fmeta["human_version"] = next_version
        fmeta["source"] = "human"
        if client_id is not None:
            fmeta["client_id"] = client_id
        current_meta[fname] = fmeta

    for uf in unlock_fields:
        manual_locks.discard(uf)

    # Auto-derive `has_defect` when defect chips/notes change without explicit `has_defect`
    if (
        ("defect_chips_json" in expanded_dirty or "defect_notes" in expanded_dirty)
        and "has_defect" not in expanded_dirty
    ):
        item.has_defect = bool(item.defect_chips_json) or bool(
            (item.defect_notes or "").strip()
        )

    # Auto-sum `pages_breakdown_json` for multi-volume bundles if `pages` not explicitly set
    bd = bd_holder[0]
    if (
        bd is not None
        and "pages_breakdown_json" in expanded_dirty
        and "pages" not in expanded_dirty
    ):
        if bd.pages_breakdown_json:
            bd.pages = sum(int(p) for p in bd.pages_breakdown_json)
        elif "pages" not in manual_locks:
            bd.pages = None

    # Keep `item_isbns` synchronized when `isbn_clean` / `isbn_formatted` is edited
    if bd is not None and (
        "isbn_clean" in expanded_dirty or "isbn_formatted" in expanded_dirty
    ):
        if "isbn_formatted" in expanded_dirty and "isbn_clean" not in expanded_dirty:
            bd.isbn_clean = clean_isbn_query(bd.isbn_formatted)
        elif "isbn_clean" in expanded_dirty and "isbn_formatted" not in expanded_dirty:
            if clean_isbn_query(bd.isbn_formatted) != bd.isbn_clean:
                bd.isbn_formatted = bd.isbn_clean
        code = book_code(bd.isbn_clean)
        if code and not isbn_forms(code):
            current_meta["isbn_checksum"] = {"status": "yellow", "warnings": [checksum_warning(code)]}
        else:
            current_meta.pop("isbn_checksum", None)
        _sync_primary_isbn(
            item,
            bd.isbn_clean,
            bd.isbn_formatted,
            source="manual",
        )

    return applied_fields


async def _handle_category_change(
    session: AsyncSession,
    item: Item,
) -> CategoryProfile | None:
    """Reload `CategoryProfile` on pre-upload category switch and detach any burned draft SKU."""
    profile = await session.get(
        CategoryProfile,
        item.category_code,
        populate_existing=True,
    )
    now_cat = utcnow()
    for lst in item.listings:
        if lst.ozon_product_id is None and (lst.offer_id or lst.pending_offer_id):
            lst.offer_id = None
            lst.pending_offer_id = None
            lst.updated_at = now_cat

    return profile


async def patch_item(
    session: AsyncSession,
    item_id: str,
    *,
    base_version: int,
    dirty_fields: Mapping[str, Any],
    unlock_fields: Sequence[str] = (),
    field_meta_updates: Mapping[str, Mapping[str, Any]] | None = None,
    client_id: str | None = None,
    expected_account_id: int | None = None,
    commit: bool = True,
) -> PatchResult:
    """Apply a field-level human `PATCH` with worker-friendly optimistic merge.

    Rules (ARCHITECTURE.md §3.1, §5.4, ADR-012):
    - If `item.version > base_version` because of background workers (`recognize_item`,
      `ozon_poll_task`, `ozon_sync`) or disjoint edits on other fields, merges `dirty_fields`
      on top of the latest version WITHOUT returning `409 Conflict`.
    - Raises `ItemConflictError` (`409`) ONLY if:
        1. The card is actively in flight to Ozon (`ozon_processing` / active upload or restore);
        2. `base_version < 1` or `base_version > item.version`;
        3. Another human edit modified the SAME field after `base_version` (`human_version > base_version`)
           to a DIFFERENT value than requested.
    - Non-empty human edits add fields to `manual_locks_json`; clearing a field (`None`, `""`,
      `[]`, `{}`) or passing `unlock_fields` removes it from `manual_locks_json`.
    - Any new or re-triggered yellow warning resets `review_confirmed = False`.
    """
    if base_version < 1:
        raise ItemConflictError(
            item_id=item_id,
            base_version=base_version,
            current_version=1,
            reason="invalid_base_version",
        )

    item, profile, account, sku_hist = await _load_item_context_for_write(
        session,
        item_id,
    )
    if item is None:
        raise ItemNotFoundError(item_id)
    if item.deleted_at is not None:
        raise ItemDeletedError(item_id)
    require_item_account(item, expected_account_id)

    if await _has_active_ozon_flight(session, item):
        raise ItemConflictError(
            item_id=item.id,
            base_version=base_version,
            current_version=item.version,
            reason="ozon_in_flight",
        )

    if base_version > item.version:
        raise ItemConflictError(
            item_id=item.id,
            base_version=base_version,
            current_version=item.version,
            reason="invalid_base_version",
        )

    expanded_dirty, category_changing = _validate_patch_inputs(
        item,
        dirty_fields,
        unlock_fields,
    )
    if category_changing:
        next_profile = await session.get(
            CategoryProfile,
            str(expanded_dirty["category_code"]),
            populate_existing=True,
        )
        if next_profile is None:
            raise InvalidPatchFieldError("Категория не найдена")
        if not next_profile.is_active:
            raise InvalidPatchFieldError(
                "Категория отключена. Выберите активную категорию или включите её в настройках"
            )

    current_meta: dict[str, Any] = copy.deepcopy(item.field_meta_json or {})
    prev_yellow_sig = _yellow_warning_signature(current_meta)
    merged_over_newer = base_version < item.version

    if merged_over_newer and expanded_dirty:
        _check_human_field_conflicts(
            item,
            current_meta,
            expanded_dirty,
            base_version=base_version,
            client_id=client_id,
        )

    # No-op idempotent fast path when nothing actually changes
    has_any_mutation = bool(expanded_dirty or unlock_fields or field_meta_updates)
    if not has_any_mutation:
        if commit:
            await session.commit()
        return PatchResult(
            item=item,
            version=item.version,
            merged_over_newer_version=merged_over_newer,
            applied_fields=[],
            manual_locks=list(item.manual_locks_json or []),
            review_confirmed=item.review_confirmed,
        )

    # Check if this is an exact retry of an already-applied human PATCH
    if (
        merged_over_newer
        and expanded_dirty
        and not unlock_fields
        and not field_meta_updates
        and all(
            _read_current_field_value(item, item.book_details, k) == v
            for k, v in expanded_dirty.items()
        )
    ):
        if commit:
            await session.commit()
        return PatchResult(
            item=item,
            version=item.version,
            merged_over_newer_version=True,
            applied_fields=[],
            manual_locks=list(item.manual_locks_json or []),
            review_confirmed=item.review_confirmed,
        )

    next_version = item.version + 1
    manual_locks = set(item.manual_locks_json or [])
    bd_holder: list[BookDetails | None] = [item.book_details]
    previous_title = ozon_title(item)

    if item.workflow_status == "recognizing" and any(
        _read_current_field_value(item, item.book_details, key) != expanded_dirty[key]
        for key in {"category_code", "isbn_clean", "isbn_formatted", "is_bundle", "bundle_count"} & expanded_dirty.keys()
    ):
        await invalidate_recognition(session, item, reason="Изменились исходные данные распознавания")

    applied_fields = _apply_human_dirty_fields(
        session,
        item,
        bd_holder,
        expanded_dirty,
        unlock_fields,
        manual_locks,
        current_meta,
        next_version=next_version,
        client_id=client_id,
    )

    # If `category_code` changed on a pre-upload draft, reload CategoryProfile and detach any
    # pre-assigned SKU from the old category (leaving it permanently burned in `sku_allocations`).
    if category_changing:
        profile = await _handle_category_change(session, item)

    # Auto-recalculate `old_price` when `price` changes (unless `old_price` is manually locked/patched)
    if (
        "price" in expanded_dirty
        and "old_price" not in expanded_dirty
        and "old_price" not in manual_locks
        and account is not None
    ):
        item.old_price = calculate_old_price(item.price, account)

    # Apply explicit `field_meta_updates` (e.g. user selecting Ozon dictionary_value_id)
    if field_meta_updates:
        for m_field, m_patch in field_meta_updates.items():
            fmeta = dict(current_meta.get(m_field) or {})
            fmeta.update(copy.deepcopy(dict(m_patch)))
            fmeta["human_version"] = next_version
            current_meta[m_field] = fmeta

    item.field_meta_json = current_meta
    text_profile = effective_text_profile(profile, account)
    generated_fields = rebuild_item_texts(
        item, text_profile, expanded_dirty.keys() | set(unlock_fields), manual_locks,
    )
    invalidate_dictionaries(item, current_meta, expanded_dirty, manual_locks, previous_title=previous_title)

    # Evaluate DB-driven soft checks (`CategoryProfile` + `OzonAccount.profile_overrides_json`)
    effective_settings = _resolve_effective_profile_settings(item, profile, account)
    _apply_profile_soft_validations(
        item,
        bd_holder[0],
        current_meta,
        expanded_dirty.keys() | generated_fields | ({"price"} if category_changing else set()),
        effective_settings,
        recheck_all_shop_rules=category_changing,
    )

    # Reset `review_confirmed` if any field newly entered yellow, changed its yellow warning,
    # or an edited content field produced a yellow warning.
    new_yellow_sig = _yellow_warning_signature(current_meta)
    has_new_or_changed_yellow = any(
        k not in prev_yellow_sig or new_yellow_sig[k] != prev_yellow_sig[k]
        for k in new_yellow_sig
    )
    edited_content_produced_yellow = any(
        fname in new_yellow_sig
        for fname in expanded_dirty
        if fname != "review_confirmed"
    )
    if has_new_or_changed_yellow or edited_content_produced_yellow:
        item.review_confirmed = False

    if (
        (set(expanded_dirty) | set(unlock_fields)) - {"review_confirmed", "stock_status", "storage_location", "hall_external_id"}
        and any(listing.ozon_product_id is not None for listing in item.listings)
    ):
        current_meta["has_unpublished_changes"] = True

    item.manual_locks_json = sorted(manual_locks)
    item.field_meta_json = current_meta
    item.search_text = compose_item_search_text(
        item,
        book_details=bd_holder[0],
        isbns=item.isbns,
        listings=item.listings,
        sku_history_entries=sku_hist,
    )
    item.version = next_version
    now = utcnow()
    item.updated_at = now
    item.shift_activity_at = now

    await session.flush()
    if commit:
        await session.commit()

    return PatchResult(
        item=item,
        version=item.version,
        merged_over_newer_version=merged_over_newer,
        applied_fields=applied_fields,
        manual_locks=item.manual_locks_json,
        review_confirmed=item.review_confirmed,
    )


def _apply_worker_field_writes(
    session: AsyncSession,
    item: Item,
    bd_holder: list[BookDetails | None],
    expanded_worker: Mapping[str, Any],
    fresh_locks: set[str],
    current_meta: dict[str, Any],
    *,
    next_version: int,
    ignore_manual_locks: bool,
) -> tuple[list[str], list[str]]:
    """Write unlocked worker fields while protecting physical fields and human manual locks."""
    written_fields: list[str] = []
    skipped_locked_fields: list[str] = []

    for fname, val in expanded_worker.items():
        # Physical dimensions, weight, and prices are never overwritten by AI even in full-reset mode
        if fname in AI_PHYSICAL_PROTECTED_FIELDS:
            skipped_locked_fields.append(fname)
            continue

        is_locked = (not ignore_manual_locks) and (fname in fresh_locks)
        if is_locked:
            skipped_locked_fields.append(fname)
            cur_val = _read_current_field_value(item, bd_holder[0], fname)
            fmeta = dict(current_meta.get(fname) or {})
            fmeta["worker_suggested"] = copy.deepcopy(val)
            if fname in PERSON_FIELDS:
                cur_val = names(cur_val)
            fmeta.pop("conflict_hint", None)
            if cur_val != val:
                fmeta["conflict_hint"] = {
                    "human_value": copy.deepcopy(cur_val),
                    "worker_value": copy.deepcopy(val),
                }
            current_meta[fname] = fmeta
            continue

        _write_field_value(item, bd_holder, session, fname, val)
        written_fields.append(fname)

        fmeta = dict(current_meta.get(fname) or {})
        fmeta["worker_version"] = next_version
        fmeta["source"] = "worker"
        fmeta.pop("worker_suggested", None)
        fmeta.pop("conflict_hint", None)
        current_meta[fname] = fmeta

    # Auto-derive `has_defect` if worker wrote unlocked defect fields
    if (
        ("defect_chips_json" in written_fields or "defect_notes" in written_fields)
        and "has_defect" not in fresh_locks
        and "has_defect" not in written_fields
    ):
        item.has_defect = bool(item.defect_chips_json) or bool(
            (item.defect_notes or "").strip()
        )

    return written_fields, skipped_locked_fields


def _merge_worker_isbns(
    session: AsyncSession,
    item: Item,
    bd_holder: list[BookDetails | None],
    written_fields: Sequence[str],
    recognized_isbns: Sequence[tuple[str, str | None, Literal["barcode", "ocr"]]],
    fresh_locks: set[str],
) -> None:
    """Sync primary ISBN & append additional bundle ISBNs into `item_isbns`."""
    bd = bd_holder[0]
    if bd is not None and "isbn_clean" in written_fields:
        _sync_primary_isbn(
            item,
            bd.isbn_clean,
            bd.isbn_formatted,
            source="ocr",
        )

    existing_isbn_set = {isbn_identity(e.isbn_clean.upper()) for e in item.isbns}
    has_any_primary = any(e.is_primary for e in item.isbns)
    for clean_code, formatted_code, src in recognized_isbns:
        norm_code = clean_isbn_query(clean_code) or clean_code.strip().upper()
        if not norm_code or isbn_identity(norm_code) in existing_isbn_set:
            continue
        make_primary = (not has_any_primary) and not {"isbn_clean", "isbn_formatted"} & fresh_locks
        item.isbns.append(
            ItemIsbn(
                item_id=item.id,
                isbn_clean=norm_code,
                isbn_formatted=formatted_code,
                is_primary=make_primary,
                source=src,
            )
        )
        existing_isbn_set.add(isbn_identity(norm_code))
        if make_primary:
            has_any_primary = True
            if bd is None:
                bd = BookDetails(item_id=item.id)
                item.book_details = bd
                session.add(bd)
                bd_holder[0] = bd
            bd.isbn_clean = norm_code
            if formatted_code and "isbn_formatted" not in fresh_locks:
                bd.isbn_formatted = formatted_code


def _merge_worker_field_meta(
    current_meta: dict[str, Any],
    field_meta_updates: Mapping[str, Mapping[str, Any]],
    fresh_locks: set[str],
    *,
    next_version: int,
    ignore_manual_locks: bool,
) -> None:
    """Merge worker `field_meta_updates` without clobbering human selections on locked fields."""
    for m_field, m_patch in field_meta_updates.items():
        fmeta = dict(current_meta.get(m_field) or {})
        if (not ignore_manual_locks) and (m_field in fresh_locks):
            # Do not overwrite human dictionary selection on locked field; store only warnings/hints
            if "catalog_conflicts" in m_patch:
                fmeta["catalog_conflicts"] = copy.deepcopy(m_patch["catalog_conflicts"])
            if "conflict_hint" in m_patch:
                fmeta["conflict_hint"] = copy.deepcopy(m_patch["conflict_hint"])
            if m_patch.get("status") == "yellow" and fmeta.get("status") != "red":
                fmeta["worker_warning"] = copy.deepcopy(dict(m_patch))
        else:
            fmeta.update(copy.deepcopy(dict(m_patch)))
            fmeta["worker_version"] = next_version
        current_meta[m_field] = fmeta


async def apply_worker_fields(
    session: AsyncSession,
    item_id: str,
    *,
    worker_fields: Mapping[str, Any],
    field_meta_updates: Mapping[str, Mapping[str, Any]] | None = None,
    recognized_isbns: Sequence[tuple[str, str | None, Literal["barcode", "ocr"]]] = (),
    expected_photos_hash: str | None = None,
    recognition_job_id: int | None = None,
    rebuild_annotation: bool = False,
    next_workflow_status: str | None = None,
    ignore_manual_locks: bool = False,
    commit: bool = True,
) -> WorkerMergeResult:
    """Apply background worker results (`recognize_item` / `ozon_poll_task`) in a short transaction.

    Enforces:
    1. AGENTS.md #4: `"price"` is strictly forbidden (`PriceForbiddenForWorkerError`), and physical
       dimensions/weight are never overwritten by AI even when `ignore_manual_locks=True`.
    2. AGENTS.md #12: If `expected_photos_hash` is provided and no longer matches the item's
       current local photos, discards the stale AI response atomically without writing anything.
       Passing `recognition_job_id` also rejects cancelled jobs when the same photos return.
    3. AGENTS.md #8 / ADR-012: Re-reads fresh `manual_locks_json` inside the locked write
       transaction and skips all human-locked fields (storing `worker_suggested` in `field_meta_json`
       for the «Вернуть вариант ИИ» button).
    4. Resets `review_confirmed = False` if any new yellow warning appears.
    """
    if "price" in worker_fields:
        raise PriceForbiddenForWorkerError(
            "Background/AI worker is strictly forbidden from writing 'price' (AGENTS.md #4)"
        )

    item, profile, account, sku_hist = await _load_item_context_for_write(
        session,
        item_id,
    )
    if item is None or item.deleted_at is not None:
        if commit and session.in_transaction():
            await session.commit()
        return WorkerMergeResult(
            applied=False,
            item=None,
            version=None,
            written_fields=[],
            skipped_locked_fields=[],
            discard_reason="item_deleted_or_missing",
        )

    if recognition_job_id is not None:
        job = (await lock_for_write(
            session,
            select(BackgroundJob).where(
                BackgroundJob.id == recognition_job_id,
                BackgroundJob.item_id == item.id,
                BackgroundJob.job_type == "recognize_item",
                BackgroundJob.status == "running",
            ),
        )).scalar_one_or_none()
        if job is None:
            if commit:
                await session.commit()
            return WorkerMergeResult(
                applied=False, item=item, version=item.version, written_fields=[],
                skipped_locked_fields=[], discard_reason="recognition_job_inactive",
            )
        expected_photos_hash = job.payload_json.get("photos_hash", "")

    if expected_photos_hash is not None:
        current_photos_hash = compute_photos_hash(item.photos)
        if current_photos_hash != expected_photos_hash:
            if commit and session.in_transaction():
                await session.commit()
            return WorkerMergeResult(
                applied=False,
                item=item,
                version=item.version,
                written_fields=[],
                skipped_locked_fields=[],
                discard_reason="stale_photos_hash",
            )

    expanded_worker = _validate_and_expand_fields(
        worker_fields,
        item.extra_attributes_json or {},
        allow_control_fields=False,
    )
    if "price" in expanded_worker:
        raise PriceForbiddenForWorkerError(
            "Background/AI worker is strictly forbidden from writing 'price' (AGENTS.md #4)"
        )

    fresh_locks = set(item.manual_locks_json or [])
    current_meta: dict[str, Any] = copy.deepcopy(item.field_meta_json or {})
    prev_yellow_sig = _yellow_warning_signature(current_meta)

    next_version = item.version + 1
    bd_holder: list[BookDetails | None] = [item.book_details]
    previous_title = ozon_title(item)

    written_fields, skipped_locked_fields = _apply_worker_field_writes(
        session,
        item,
        bd_holder,
        expanded_worker,
        fresh_locks,
        current_meta,
        next_version=next_version,
        ignore_manual_locks=ignore_manual_locks,
    )

    _merge_worker_isbns(
        session,
        item,
        bd_holder,
        written_fields,
        recognized_isbns,
        fresh_locks,
    )

    if field_meta_updates:
        _merge_worker_field_meta(
            current_meta,
            field_meta_updates,
            fresh_locks,
            next_version=next_version,
            ignore_manual_locks=ignore_manual_locks,
        )

    if ignore_manual_locks:
        # Preserve locks on physical fields (price, dimensions, weight) even when resetting text
        fresh_locks = {f for f in fresh_locks if f in AI_PHYSICAL_PROTECTED_FIELDS}
        item.manual_locks_json = sorted(fresh_locks)

    item.field_meta_json = current_meta
    text_profile = effective_text_profile(profile, account)
    generated_fields = rebuild_item_texts(
        item, text_profile, [*written_fields, "annotation_plot"] if rebuild_annotation else written_fields,
        fresh_locks | ({"annotation_final"} & set(written_fields)),
    )
    invalidate_dictionaries(item, current_meta, written_fields, fresh_locks, previous_title=previous_title)
    effective_settings = _resolve_effective_profile_settings(item, profile, account)
    _apply_profile_soft_validations(
        item,
        bd_holder[0],
        current_meta,
        set(written_fields) | generated_fields,
        effective_settings,
    )

    new_yellow_sig = _yellow_warning_signature(current_meta)
    if any(
        k not in prev_yellow_sig or new_yellow_sig[k] != prev_yellow_sig[k]
        for k in new_yellow_sig
    ):
        item.review_confirmed = False

    if next_workflow_status is not None:
        item.workflow_status = next_workflow_status

    item.field_meta_json = current_meta
    item.search_text = compose_item_search_text(
        item,
        book_details=bd_holder[0],
        isbns=item.isbns,
        listings=item.listings,
        sku_history_entries=sku_hist,
    )
    item.version = next_version
    now = utcnow()
    item.updated_at = now
    item.shift_activity_at = now

    await session.flush()
    if commit:
        await session.commit()

    return WorkerMergeResult(
        applied=True,
        item=item,
        version=item.version,
        written_fields=written_fields,
        skipped_locked_fields=skipped_locked_fields,
        discard_reason=None,
    )
