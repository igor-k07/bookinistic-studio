"""Replace one Seller API key on the machine hosting Studio."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import re
import stat
import sys
import warnings
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv.parser import Binding, parse_stream
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from backend.config import PROJECT_ROOT, Settings
from backend.db.models import OzonAccount
from backend.db.session import create_db_engine, create_session_factory
from backend.services.ozon_client import (
    OzonClient,
    OzonError,
    OzonHTTPError,
    credential_slot,
    env_names,
)

ENV_PATH = PROJECT_ROOT / ".env"


class RotationError(RuntimeError):
    """A message safe to display without configuration values."""


def read_env(path: Path) -> tuple[str, os.stat_result]:
    if path.is_symlink() or not path.is_file():
        raise RotationError("Нужен обычный файл .env в каталоге Студии.")
    # Opening with write access checks the permissions of the original file.
    with path.open("r+", encoding="utf-8", newline="") as current:
        return current.read(), os.fstat(current.fileno())


def updated_env(text: str, name: str, key: str) -> str:
    # A single visible token preserves HTTP header and dotenv parsing semantics.
    if re.fullmatch(r"[A-Za-z0-9._~+/=-]+", key) is None:
        raise RotationError("Проверьте формат нового ключа.")
    bindings = list(parse_stream(StringIO(text, newline="")))
    matches = [binding for binding in bindings if binding.key == name]
    if len(matches) != 1 or matches[0].value is None or any(binding.error for binding in bindings):
        raise RotationError("Проверьте синтаксис .env и наличие одной строки для выбранного ключа.")

    def replace(binding: Binding) -> str:
        original = binding.original.string
        leading = re.match(r"\s*", original)[0]
        ending = re.search(r"(?:\r\n|\n|\r)?\Z", original)[0]
        return f"{leading}{name}='{key}'{ending}"

    return "".join(replace(binding) if binding is matches[0] else binding.original.string for binding in bindings)


def copy_windows_dacl(source: Path, target: Path) -> None:
    """Protect the empty staging file with the original Windows access list."""
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    get_security = security.GetFileSecurityW
    get_security.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    set_security = security.SetFileSecurityW
    set_security.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p)
    dacl = 0x00000004
    size = wintypes.DWORD()
    get_security(str(source), dacl, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = ctypes.create_string_buffer(size.value)
    if not get_security(str(source), dacl, descriptor, size, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not set_security(str(target), dacl, descriptor):
        raise ctypes.WinError(ctypes.get_last_error())


def ensure_current(path: Path, original: str, original_stat: os.stat_result) -> None:
    text, current = read_env(path)
    fields = ("st_dev", "st_ino", "st_mtime_ns", "st_ctime_ns", "st_mode", "st_uid", "st_gid")
    if text != original or any(getattr(current, field) != getattr(original_stat, field) for field in fields):
        raise RotationError("Файл .env изменился. Запустите проверку заново.")


def store_env(path: Path, original: str, original_stat: os.stat_result, updated: str) -> None:
    # Serialize concurrent rotations on this installation during the file update.
    lock = path.with_name(".env.rotate-lock")
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise RotationError("Файл .env уже обновляется другой копией утилиты.") from None
    draft: Path | None = None
    try:
        ensure_current(path, original, original_stat)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent,
            prefix=".env.rotate-", delete=False,
        ) as handle:
            draft = Path(handle.name)
            if os.name == "nt":
                copy_windows_dacl(path, draft)
            else:
                local = os.fstat(handle.fileno())
                if (local.st_uid, local.st_gid) != (original_stat.st_uid, original_stat.st_gid):
                    os.fchown(handle.fileno(), original_stat.st_uid, original_stat.st_gid)
                os.fchmod(handle.fileno(), stat.S_IMODE(original_stat.st_mode))
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        ensure_current(path, original, original_stat)
        draft.replace(path)
    finally:
        if draft is not None:
            draft.unlink(missing_ok=True)
        lock.rmdir()


async def load_accounts(settings: Settings) -> list[OzonAccount]:
    url = make_url(settings.database_url)
    if url.get_backend_name() == "sqlite":
        database = url.database
        if not database or not (PROJECT_ROOT / database).is_file():
            raise RotationError("База Студии не найдена. Сначала настройте кабинет в приложении.")
    engine = create_db_engine(settings.database_url)
    try:
        async with create_session_factory(engine)() as session:
            accounts = await session.scalars(select(OzonAccount).order_by(OzonAccount.name, OzonAccount.code))
            return [
                account for account in accounts
                if (slot := credential_slot(account)) is not None and (slot == "test") == account.is_test
            ]
    finally:
        await engine.dispose()


async def rotate(path: Path, *, test_only: bool) -> None:
    original, original_stat = read_env(path)
    settings = Settings(_env_file=path)
    accounts = await load_accounts(settings)
    if test_only:
        accounts = [account for account in accounts if account.is_test and account.code == "TS"]
    if not accounts:
        raise RotationError("В базе нет кабинетов с настроенным комплектом реквизитов.")
    print("Выберите кабинет Ozon. Нажмите Enter для отмены.")
    for index, account in enumerate(accounts, start=1):
        print(f"  {index}. {account.name} ({account.code})")
    choice = input("Номер кабинета: ").strip()
    if not choice:
        print("Замена отменена.")
        return
    if not choice.isascii() or not choice.isdecimal() or len(choice) > len(str(len(accounts))):
        raise RotationError("Выберите номер из списка.")
    index = int(choice)
    if not 1 <= index <= len(accounts):
        raise RotationError("Выберите номер из списка.")
    account = accounts[index - 1]
    client_id_env, api_key_env = account.client_id_env, account.api_key_env
    if not getattr(settings, client_id_env.lower()):
        raise RotationError("У выбранного кабинета не заполнен Client ID.")
    if any(name.upper() == api_key_env for name in os.environ):
        raise RotationError("Ключ кабинета переопределён переменной окружения. Для замены через .env уберите переопределение.")

    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        key = getpass.getpass("Новый ключ Ozon (ввод скрыт): ")
    if not key:
        print("Замена отменена.")
        return
    updated = updated_env(original, api_key_env, key)
    candidate = settings.model_copy(update={api_key_env.lower(): key})
    async with OzonClient.for_account(account, candidate) as client:
        access = await client.key_access()
    if not access.supports_studio:
        raise RotationError("Ключу не хватает прав для синхронизации каталога или выгрузки.")
    if not access.has_studio_roles:
        raise RotationError("Нужен ограниченный ключ с ролями Product и Description Category. Допустима роль Barcode.")
    if access.expires_at is not None and access.expires_at <= datetime.now(UTC):
        raise RotationError("Срок действия нового ключа истёк.")

    print("Подключение и основные права подтверждены.")
    if access.expires_at is not None:
        print(f"Ключ действует до {access.expires_at.astimezone():%d.%m.%Y %H:%M %Z}.")
    else:
        print("Срок не удалось определить.")
    if account.auto_generate_barcode:
        barcode = "доступна" if access.supports_barcode else "недоступна для этого ключа"
        print(f"Генерация штрихкодов Ozon: {barcode}.")
    if input(f"Заменить ключ кабинета {account.name} ({account.code})? Введите ДА: ").strip().casefold() != "да":
        print("Замена отменена.")
        return
    store_env(path, original, original_stat, updated)
    print("Ключ сохранён. Перезапустите Студию и нажмите «Проверить подключение» в настройках кабинета.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-only", action="store_true", help="Предложить только тестовый кабинет TS.")
    args = parser.parse_args()
    try:
        asyncio.run(rotate(ENV_PATH, test_only=args.test_only))
    except (KeyboardInterrupt, EOFError):
        print("\nЗамена отменена.")
    except RotationError as exc:
        print(exc, file=sys.stderr)
        return 1
    except getpass.GetPassWarning:
        print("Откройте утилиту в терминале, который поддерживает скрытый ввод.", file=sys.stderr)
        return 1
    except OzonHTTPError as exc:
        print(f"Ozon не подтвердил подключение (HTTP {exc.status_code}). Проверьте ключ и Client ID.", file=sys.stderr)
        return 1
    except OzonError:
        print("Не удалось проверить новый ключ. Повторите попытку позже.", file=sys.stderr)
        return 1
    except (OSError, ValueError, SQLAlchemyError):
        print("Проверьте доступ к .env и базе Студии, конфигурацию и права на запись.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
