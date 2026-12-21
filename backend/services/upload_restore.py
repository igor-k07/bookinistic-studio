"""One-card publication and resumable archive restoration. No network calls in transactions."""

from __future__ import annotations

import hashlib
import json
from asyncio import sleep
from decimal import Decimal, InvalidOperation
from time import monotonic

from backend.db.models import CategoryProfile, utcnow
from backend.services.dictionaries import ReviewConflict
from backend.services.media import TemplateUrlPublisher
from backend.services.ozon_client import OzonClient, OzonError, OzonHTTPError
from backend.services.ozon_sync.batches import update_quarantine
from backend.services.ozon_sync.photos import read_photo_observation
from backend.services.ozon_sync.types import positive_id
from backend.services.sku import SkuServiceError
from backend.services.upload_payload import PublicationError, build_payload
from backend.services.upload_state import (
    Card, checkpoint, fail, finish, prepare, resolve_old_price_mode, save_rename, transaction,
)
from backend.services.worker import JobExecutionContext


def refusal(details, *, rename: bool = False) -> PublicationError:
    text = json.dumps(details, ensure_ascii=False).lower()
    obsolete = any(code in text for code in (
        "category_obsolete", "category_deprecated", "category_is_outdated", "outdated_category",
        "устаревшая категория", "категория устарела", "устаревшей категории",
    ))
    if rename:
        message = "Ozon отклонил смену артикула."
    elif obsolete:
        message = "Ozon отклонил устаревшую категорию."
    elif discount_only(details) or "discount_for_" in text or "old_price" in text:
        message = "Проверьте зачёркнутую цену и размер скидки."
    elif "name" in text and "500" in text:
        message = "Сократите название до 500 символов."
    else:
        message = "Ozon отклонил данные карточки."
    return PublicationError(message, details=details, fallback=rename or obsolete, rejected=not rename)


async def observe(client: OzonClient, pid: int, offers: set[str], *, archive: bool = False) -> dict:
    rows = await client.product_info(product_ids=[pid])
    if len(rows) != 1 or rows[0].get("id") != pid or rows[0].get("offer_id") not in offers:
        raise PublicationError("Не удалось подтвердить товар и артикул в Ozon. Проверьте каталог.")
    info = rows[0]
    if type(info.get("is_archived")) is not bool or info["is_archived"] and not archive:
        raise PublicationError("Не удалось подтвердить активную карточку на Ozon.")
    return info


def keep_photos(payload: dict, info: dict) -> list[str]:
    photos = read_photo_observation(info)
    if photos is None or set(info["primary_image"] + info["images"]) != set(photos.cdn_urls):
        raise PublicationError("Ozon ещё не подтвердил полный список CDN-фото. Повторите проверку позже.")
    if photos.cdn_urls:
        payload.update(primary_image=photos.cdn_urls[0], images=list(photos.cdn_urls[1:]))
    return list(photos.cdn_urls)


async def submit(ctx: JobExecutionContext, client: OzonClient, card: Card, payload: dict, restoring: bool) -> dict:
    listing = card.listing
    pid, offer = listing.ozon_product_id, listing.offer_id
    if "old_price" not in payload:
        old_price_mode, old_price_state = "omit", None
    elif payload["old_price"] == "":
        old_price_mode, old_price_state = "clear", ""
    else:
        old_price_mode, old_price_state = "set", str(payload["old_price"])
    state = {
        "offer": offer, "pid": pid, "restore": restoring, "version": card.item.version,
        "pair": [payload["description_category_id"], payload["type_id"]],
        "price": payload["price"], "old_price": old_price_state, "old_price_mode": old_price_mode,
        "user_id": ctx.triggered_by_user_id,
        "operation": "update" if pid else "create",
    }
    reset = False
    if not pid:
        if await client.product_info(offer_ids=[offer]):
            raise PublicationError("Артикул уже есть в Ozon. Сверьте карточку перед повтором.")
    else:
        info = await observe(client, pid, {offer}, archive=restoring)
        if restoring:
            state["operation"] = "restore_renamed" if listing.pending_offer_id else "restore_kept_sku"
            if info["is_archived"]:
                reply = await client.unarchive_product(pid)
                if reply.get("result") is not True or reply.get("errors"):
                    raise PublicationError("Ozon не подтвердил выход из архива.", details=reply)
            photos = read_photo_observation(info)
            if photos is None:
                raise PublicationError("Не удалось сверить фотографии восстанавливаемого экземпляра.")
            state["previous_urls"] = list(photos.cdn_urls)
            previous = card.state.get("previous_urls")
            reset = previous is None or previous == state["previous_urls"]
            if previous is not None:
                # A lost response must never promote new employee photos to the reset baseline.
                state["previous_urls"] = previous
            async with transaction(ctx) as (_, current):
                current.listing.restore_stage = "unarchived"
                current.listing.ozon_status = "active"
                checkpoint(current, state)
            listing.restore_stage = "unarchived"
        if not reset:
            keep_photos(payload, info)
    if reset or not pid:
        profile = CategoryProfile(template_image_url=card.template)
        images = TemplateUrlPublisher().get_public_image_urls(
            card.item, profile, "restore_reset" if reset else "create", listing=listing,
        )
        if not images:
            raise PublicationError("Не удалось подготовить шаблон фото.")
        state["template"] = images[0]
        payload["images"] = images

    state["content_hash"] = content_hash(payload)
    try:
        return await send_import(ctx, client, state, payload)
    except PublicationError as exc:
        if not can_omit(state, exc):
            raise
        return await retry_import(ctx, client, state, payload, pid)


def content_hash(payload: dict) -> str:
    # Only photos and the optional old price may differ on a resumed import.
    fields = {k: v for k, v in payload.items() if k not in {"images", "primary_image", "old_price"}}
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def discount_only(details) -> bool:
    if isinstance(details, list):
        return bool(details) and all(discount_only(row) for row in details)
    if not isinstance(details, dict):
        return False
    if details.get("errors"):
        return discount_only(details["errors"])
    if details.get("field") == "old_price":
        return True
    code = details.get("code")
    return isinstance(code, str) and code.lower() in {
        "discount_for_low_price_is_too_small", "discount_for_average_price_is_too_small",
        "discount_for_high_price_is_too_small", "discount_too_big",
    }


def can_omit(state: dict, error: PublicationError) -> bool:
    return (error.rejected and state.get("content_hash") is not None
            and resolve_old_price_mode(state) == "set"
            and not state.get("retry_started") and not state.get("price_attempted")
            and discount_only(error.details))


async def retry_import(ctx: JobExecutionContext, client: OzonClient, state: dict,
                       payload: dict | None, pid: int | None) -> dict:
    async with transaction(ctx) as (session, current):
        if (current.item.version != state["version"] or current.listing.offer_id != state["offer"]
                or current.state.get("task_id") != state.get("task_id")):
            raise PublicationError("Карточка изменилась перед повторной отправкой.")
        if payload is None:
            payload = await build_payload(session, current.item, current.listing, current.profile,
                                          current.account, batch=bool(ctx.payload.get("batch")))
            payload["offer_id"] = state["offer"]
        if content_hash(payload) != state.get("content_hash"):
            raise PublicationError("Данные выгрузки изменились. Проверьте карточку.")
        pid = pid or current.listing.ozon_product_id

    payload = dict(payload)
    payload.pop("old_price", None)
    if pid:
        info = await observe(client, pid, {state["offer"]})
        payload.pop("primary_image", None)
        payload.pop("images", None)
        urls = keep_photos(payload, info)
        if state["restore"] and state.get("template") and urls == state.get("previous_urls"):
            payload.pop("primary_image", None)
            payload["images"] = [state["template"]]
    else:
        if await client.product_info(offer_ids=[state["offer"]]):
            raise PublicationError("Артикул уже есть в Ozon. Сверьте карточку перед повтором.")
        payload["images"] = [state["template"]]

    # Reserve the one retry before the network call, including on manual polling.
    async with transaction(ctx) as (_, current):
        if (current.item.version != state["version"] or current.listing.offer_id != state["offer"]
                or current.state.get("task_id") != state.get("task_id")
                or current.listing.ozon_product_id not in (None, pid)):
            raise PublicationError("Карточка изменилась перед повторной отправкой.")
        state["retry_started"] = True
        checkpoint(current, state)
    retry = dict(state, pid=pid, old_price=None, old_price_mode="omit")
    return await send_import(ctx, client, retry, payload)


async def send_import(ctx: JobExecutionContext, client: OzonClient, state: dict, payload: dict) -> dict:
    try:
        result = await client.submit_product(payload)
    except OzonHTTPError as exc:
        if exc.status_code in (400, 422) and discount_only(exc.data):
            raise refusal(exc.data) from None
        raise
    if result.get("errors"):
        raise refusal(result["errors"])
    task_id = positive_id((result.get("result") or {}).get("task_id"))
    if not task_id:
        raise PublicationError("Ozon не вернул номер задачи. Проверьте карточку.", details=result)
    state["task_id"] = task_id
    async with transaction(ctx) as (_, current):
        current.listing.last_task_id = task_id
        current.item.workflow_status = "ozon_processing"
        current.item.shift_activity_at = utcnow()
        current.listing.ozon_status = "processing"
        if state["restore"]:
            current.listing.restore_stage = "attributes_submitted"
        checkpoint(current, state)
    return state


async def poll(client: OzonClient, state: dict, manual: bool) -> int | None:
    deadline = monotonic() + 900
    for delay in ([0] if manual else [3, 10, 30] + [120] * 7):
        if monotonic() + delay > deadline:
            break
        if delay:
            await sleep(delay)
        reply = await client.import_status(state["task_id"])
        rows = (reply.get("result") or {}).get("items")
        if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("offer_id") != state["offer"]:
            raise PublicationError("Ответ по задаче не соответствует артикулу.", details=reply)
        row = rows[0]
        if row.get("errors") or row.get("status") == "failed":
            if row.get("status") in {"pending", "processing"}:
                raise PublicationError("Ozon ещё обрабатывает карточку.", details=row)
            if positive_id(row.get("product_id")) and state["pid"] not in (None, row["product_id"]):
                raise PublicationError("Ответ по задаче не соответствует товару.", details=row)
            raise refusal(row)
        if row.get("status") in {"pending", "processing"}:
            continue
        pid = positive_id(row.get("product_id"))
        if row.get("status") not in {"imported", "skipped"} or row.get("errors") != []:
            raise PublicationError("Ozon не подтвердил завершение задачи.", details=row)
        if not pid or state["pid"] not in (None, pid):
            raise PublicationError("Ozon не подтвердил идентификатор товара.", details=row)
        return pid
    return None


def verified_prices(info: dict, state: dict) -> bool:
    statuses = info.get("statuses") or {}
    if statuses.get("status_failed") != "":
        if statuses.get("status_failed"):
            raise refusal({"statuses": statuses, "errors": info.get("errors")})
        raise PublicationError("Нет подтверждения статуса товара от Ozon.", details=statuses)
    try:
        actual_price = Decimal(str(info["price"]))
    except (InvalidOperation, KeyError):
        raise PublicationError("Ozon не вернул полные данные о ценах.") from None
    if not actual_price.is_finite():
        raise PublicationError("Не удалось проверить цены товара.")
    mode = resolve_old_price_mode(state)
    if mode == "omit":
        return actual_price == Decimal(state["price"])
    try:
        old_price = info["old_price"]
        actual_old = Decimal("0" if old_price == "" else str(old_price))
    except (InvalidOperation, KeyError):
        raise PublicationError("Ozon не вернул полные данные о ценах.") from None
    if not actual_old.is_finite():
        raise PublicationError("Не удалось проверить цены товара.")
    expected_old = Decimal(state["old_price"]) if mode == "set" else Decimal("0")
    return actual_price == Decimal(state["price"]) and actual_old == expected_old


async def correct_price(ctx: JobExecutionContext, client: OzonClient, card: Card,
                        info: dict, state: dict) -> None:
    mode = resolve_old_price_mode(state)
    payload = {
        "offer_id": info["offer_id"], "product_id": info["id"], "currency_code": "RUB",
        "price": state["price"], "auto_action_enabled": card.account.auto_action_enabled,
    }
    if mode == "set":
        payload["old_price"] = state["old_price"]
    elif mode == "clear":
        payload["old_price"] = "0"

    for attempt in range(2):
        try:
            reply = await client.update_price(payload)
        except OzonHTTPError as exc:
            error = PublicationError("Ozon не подтвердил цену. Проверьте её в кабинете.",
                                     field="price", details=exc.data or {"status": exc.status_code})
            retryable = exc.status_code in (400, 422) and discount_only(exc.data)
        else:
            result = reply.get("result")
            row = result[0] if isinstance(result, list) and len(result) == 1 else None
            if (not isinstance(row, dict) or row.get("offer_id") != info["offer_id"]
                    or row.get("product_id") != info["id"]):
                raise PublicationError("Ozon не обновил цену.", field="price", details=reply)
            if row.get("errors") == [] and row.get("updated") is True:
                return
            error = PublicationError("Ozon не обновил цену.", field="price", details=reply)
            retryable = row.get("updated") is False and discount_only(row.get("errors"))
        if attempt or mode != "set" or not retryable:
            raise error
        state.update(old_price_mode="omit", old_price=None)
        async with transaction(ctx) as (_, current):
            checkpoint(current, state)
        payload.pop("old_price")


async def verify(ctx: JobExecutionContext, client: OzonClient, card: Card, pid: int, state: dict) -> dict:
    offers = {state["offer"]}
    if state["restore"]:
        offers.add(card.listing.pending_offer_id or card.listing.offer_id)
    info = await observe(client, pid, offers)
    # A validated task/offer/product tuple establishes identity even on a failed post-check.
    async with transaction(ctx) as (_, current):
        if current.state.get("task_id") != state["task_id"] or current.listing.ozon_product_id not in (None, pid):
            raise PublicationError("Привязка изменилась во время проверки.")
        current.listing.ozon_product_id = pid
        update_quarantine(current.listing, info)
    if not verified_prices(info, state):
        if state.get("price_attempted"):
            raise PublicationError("Цена ещё не подтверждена. Проверьте её в кабинете Ozon.", field="price")
        state["price_attempted"] = True
        async with transaction(ctx) as (_, current):
            checkpoint(current, state)
        await correct_price(ctx, client, card, info, state)
        info = await observe(client, pid, offers)
        if not verified_prices(info, state):
            raise PublicationError("Цена на Ozon отличается от отправленной.", field="price")
    return info


async def rename(ctx: JobExecutionContext, client: OzonClient, card: Card, state: dict, info: dict) -> dict:
    new = card.listing.pending_offer_id or card.listing.offer_id
    if info["offer_id"] != new:
        if not card.listing.pending_offer_id:
            raise PublicationError("Проверьте артикул в Ozon.")
        try:
            reply = await client.rename_product(state["offer"], new)
        except OzonHTTPError as exc:
            if exc.status_code in {400, 409, 422} and exc.data:
                raise refusal(exc.data, rename=True) from None
            raise
        if reply.get("errors"):
            raise refusal(reply["errors"], rename=True)
        if reply.get("errors") != []:
            raise PublicationError("Нет подтверждения смены артикула.", details=reply)
        info = await observe(client, info["id"], {new})
        if not verified_prices(info, state):
            raise PublicationError("После смены артикула цена не подтвердилась.", field="price")
    await save_rename(ctx, new)
    return info


async def barcode(client: OzonClient, info: dict) -> str | None:
    if info.get("barcodes"):
        return None
    try:
        if not await client.can_generate_barcode():
            return "У ключа нет разрешения на создание штрихкода."
        reply = await client.generate_barcode(info["id"])
        if not reply.get("errors"):
            return None
    except OzonError:
        pass
    return "Проверьте штрихкод в кабинете Ozon. Генерация не подтверждена."


async def _publish(ctx: JobExecutionContext) -> None:
    async with transaction(ctx) as (_, card):
        state = card.state
    payload = None
    manual = ctx.job_type == "ozon_poll_task"
    restoring = ctx.job_type == "ozon_restore"
    if not state.get("task_id"):
        if manual:
            raise PublicationError("Нет незавершённой задачи Ozon.")
        card, payload = await prepare(ctx, restoring)
    async with OzonClient.for_account(card.account, ctx.settings) as client:
        if not state.get("task_id"):
            state = await submit(ctx, client, card, payload, restoring)
        elif state["restore"]:
            await observe(client, state["pid"], {state["offer"], card.listing.pending_offer_id or card.listing.offer_id})
        while True:
            pid = None
            try:
                pid = await poll(client, state, manual)
                if pid is None:
                    async with transaction(ctx) as (_, current):
                        current.item.workflow_status = "ozon_processing"
                        current.listing.ozon_status = "processing"
                        checkpoint(current, state)
                    return
                info = await verify(ctx, client, card, pid, state)
                break
            except PublicationError as exc:
                if not can_omit(state, exc):
                    raise
                pid = pid or state["pid"] or positive_id(exc.details.get("product_id"))
                state = await retry_import(ctx, client, state, payload, pid)
        if state["restore"]:
            info = await rename(ctx, client, card, state, info)
        warning = await barcode(client, info) if card.account.auto_generate_barcode else None
        await finish(ctx, state, info, warning)


async def publish(ctx: JobExecutionContext) -> None:
    try:
        await _publish(ctx)
        return
    except PublicationError as exc:
        error = exc
    except OzonHTTPError as exc:
        error = refusal(exc.data) if exc.data else PublicationError(f"Ozon вернул HTTP {exc.status_code}. Повторите позже.")
    except OzonError as exc:
        error = PublicationError(f"Не удалось получить ответ Ozon. {exc}")
    except ReviewConflict as exc:
        error = PublicationError(str(exc))
    except SkuServiceError:
        error = PublicationError("Проверьте артикул и остаток пула номеров в настройках кабинета.")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        error = PublicationError("Проверьте настройки категории и формат ответа Ozon.", details={"error": type(exc).__name__})
    message = await fail(ctx, error)
    raise PublicationError(message) from None
