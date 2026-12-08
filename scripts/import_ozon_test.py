"""Queue the initial import of the fourth Ozon account on the running app's database."""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from backend.config import get_settings
from backend.db.models import OzonAccount
from backend.db.session import begin_immediate_if_sqlite, create_db_engine, create_session_factory
from backend.services.ozon_client import OzonClient, OzonError, credential_slot
from backend.services.worker import DuplicateActiveJobError, enqueue_job


async def run(*, check_barcode: bool) -> None:
    settings = get_settings()
    engine = create_db_engine(settings.database_url)
    try:
        async with create_session_factory(engine)() as session:
            if not check_barcode:
                await begin_immediate_if_sqlite(session)
            accounts = list(await session.scalars(select(OzonAccount).where(OzonAccount.is_test.is_(True))))
            if len(accounts) != 1 or credential_slot(accounts[0]) != "test":
                raise ValueError("Нужен ровно один тестовый кабинет с реквизитами OZON_TEST_*")
            account = accounts[0]
            if not check_barcode:
                if not settings.ozon_test_client_id or not settings.ozon_test_api_key:
                    raise ValueError("Укажите OZON_TEST_CLIENT_ID и OZON_TEST_API_KEY в .env")
                job = await enqueue_job(session, job_type="ozon_catalog_sync", account_id=account.id)
                await session.commit()
                print(f"Импорт кабинета {account.code} поставлен в очередь. Статус: /api/jobs/{job.id}")
                return

        async with OzonClient.for_account(account, settings) as client:
            allowed = await client.can_generate_barcode()
        print(f"POST /v1/barcode/generate для {account.code}: {'разрешён' if allowed else 'нет доступа'}")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-barcode", action="store_true", help="Проверить право генерации штрихкода")
    args = parser.parse_args()
    try:
        asyncio.run(run(check_barcode=args.check_barcode))
    except (ValueError, DuplicateActiveJobError, OzonError) as exc:
        parser.exit(1, f"{exc}\n")
    except OperationalError:
        parser.exit(1, "Не удалось открыть БД приложения. Проверьте DATABASE_URL и uv run alembic upgrade head.\n")


if __name__ == "__main__":
    main()
