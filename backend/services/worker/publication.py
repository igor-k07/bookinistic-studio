"""Authenticated entry points and dispatch for the single publication lane."""

from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import utcnow
from backend.services.dictionary_fields import UnboundOzonCategoryError, target_for
from backend.services.ozon_sync.batches import active_ozon_items
from backend.services.upload_payload import PublicationError
from backend.services.upload_restore import publish
from backend.services.upload_state import lock_card
from backend.services.worker.queue import enqueue_job

PUBLICATION_HANDLERS = dict.fromkeys(("ozon_upload", "ozon_restore", "ozon_poll_task"), publish)


async def queue_publications(session: AsyncSession, account: int, ids: list[str], action: str, user: int):
    # All callers lock items in the same order. Preserve the employee's selection order in the queue.
    cards = {key: await lock_card(session, key, account) for key in sorted(ids)}
    if await active_ozon_items(session, set(ids)):
        raise PublicationError("Для карточки уже выполняется операция Ozon.")
    jobs = []
    for key in ids:
        card = cards[key]
        restoring = bool(card.item.field_meta_json.get("restoration"))
        pending = bool(card.state.get("task_id"))
        if card.item.workflow_status == "recognizing":
            raise PublicationError("Дождитесь окончания распознавания.")
        if action == "poll":
            if not pending:
                raise PublicationError("Нет незавершённой задачи Ozon.")
            job_type = "ozon_poll_task"
        elif action == "restore":
            if not restoring or not card.listing.ozon_product_id:
                raise PublicationError("Откройте архивную карточку для проверки.")
            job_type = "ozon_restore"
        else:
            if pending or restoring or card.listing.ozon_status in {"archived", "processing"}:
                raise PublicationError("Проверьте статус отправки или продолжите восстановление.")
            try:
                target_for(card.item, card.listing, card.profile, card.account)
            except UnboundOzonCategoryError as exc:
                raise PublicationError(str(exc)) from exc
            job_type = "ozon_upload"
        jobs.append(await enqueue_job(
            session, job_type=job_type, item_id=key, account_id=account,
            triggered_by_user_id=user, payload={"batch": action == "batch"},
        ))
        card.item.shift_activity_at = utcnow()
    return jobs
