"""One-card publication and resumable archive restoration. No network calls in transactions."""

from __future__ import annotations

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
from backend.services.upload_payload import PublicationError
from backend.services.upload_state import Card, checkpoint, fail, finish, prepare, save_rename, transaction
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
    elif "discount_for_" in text or "old_price" in text:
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


def keep_photos(payload: dict, info: dict) -> None:
    photos = read_photo_observation(info)
    if photos is None or set(info["primary_image"] + info["images"]) != set(photos.cdn_urls):
        raise PublicationError("Ozon ещё не подтвердил полный список CDN-фото. Повторите проверку позже.")
    if photos.cdn_urls:
        payload.update(primary_image=photos.cdn_urls[0], images=list(photos.cdn_urls[1:]))


async def submit(ctx: JobExecutionContext, client: OzonClient, card: Card, payload: dict, restoring: bool) -> dict:
    listing = card.listing
    pid, offer = listing.ozon_product_id, listing.offer_id
    state = {
        "offer": offer, "pid": pid, "restore": restoring, "version": card.item.version,
        "pair": [payload["description_category_id"], payload["type_id"]],
        "price": payload["price"], "old_price": payload["old_price"], "user_id": ctx.triggered_by_user_id,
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

    result = await client.submit_product(payload)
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
        if restoring:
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
        old_price = info["old_price"]
        prices = [Decimal(str(info["price"])), Decimal("0" if old_price == "" else str(old_price))]
    except (InvalidOperation, KeyError):
        raise PublicationError("Ozon не вернул полные данные о ценах.") from None
    if not all(p.is_finite() for p in prices):
        raise PublicationError("Не удалось проверить цены товара.")
    return prices == [Decimal(state["price"]), Decimal(state["old_price"] or "0")]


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
        try:
            reply = await client.update_price({
                "offer_id": info["offer_id"], "product_id": pid, "currency_code": "RUB",
                "price": state["price"], "old_price": state["old_price"] or "0",
                "auto_action_enabled": card.account.auto_action_enabled,
            })
        except OzonHTTPError as exc:
            raise PublicationError("Ozon не подтвердил цену. Проверьте её в кабинете.",
                                   field="price", details=exc.data or {"status": exc.status_code}) from None
        result = reply.get("result")
        if (not isinstance(result, list) or len(result) != 1 or result[0].get("errors") != []
                or result[0].get("updated") is not True or result[0].get("offer_id") != info["offer_id"]
                or result[0].get("product_id") != pid):
            raise PublicationError("Ozon не обновил цену.", field="price", details=reply)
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
        pid = await poll(client, state, manual)
        if pid is None:
            async with transaction(ctx) as (_, current):
                current.item.workflow_status = "ozon_processing"
                current.listing.ozon_status = "processing"
                checkpoint(current, state)
            return
        info = await verify(ctx, client, card, pid, state)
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
