"""Shared test factories and SQLite DB provisioning helpers for backend pytest suites."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from backend.config import PROJECT_ROOT
from backend.db.models import (
    Base,
    CategoryProfile,
    Item,
    OzonAccount,
    OzonListing,
    User,
)
from backend.db.session import create_db_engine, create_session_factory

type DbEnv = tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path]


def make_alembic_config(db_url: str) -> Config:
    """Build an Alembic Config pointing at the workspace migrations for `db_url`."""
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option(
        "script_location",
        str(PROJECT_ROOT / "backend" / "db" / "migrations"),
    )
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def migrate_without_catalog_seed(cfg: Config) -> None:
    command.upgrade(cfg, "0003_seed_initial_admin")
    command.stamp(cfg, "0004_seed_ozon_settings")  # Data only. Tests seed their own cabinets.
    command.upgrade(cfg, "head")


async def init_sqlite_db(
    db_path: Path,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession], str]:
    """Create a file-backed SQLite database via `Base.metadata.create_all`."""
    url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    engine = create_db_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    return engine, factory, url


async def seed_test_account_and_bk_profile(
    session: AsyncSession,
) -> tuple[User, OzonAccount, CategoryProfile]:
    """Create standard test employee, TS test account (is_test=True), and BK profile."""
    user = User(name="Мария", role="manager")
    account = OzonAccount(
        code="TS",
        name="Тестовый кабинет",
        color_hex="#2563EB",
        is_test=True,
        client_id_env="OZON_TEST_CLIENT_ID",
        api_key_env="OZON_TEST_API_KEY",
        vat_rate="0",
        auto_action_enabled="DISABLED",
        old_price_enabled=True,
        old_price_markup_pct=25,
        old_price_low_threshold_rub=400,
        old_price_min_diff_rub=21,
        old_price_min_discount_pct=5.0,
        old_price_high_threshold_rub=10000,
        old_price_high_min_diff_rub=501,
    )
    profile = CategoryProfile(
        category_code="BK",
        sku_code="BK",
        display_name="Книги",
        ozon_category_id=200001485,
        ozon_type_id=971445087,
        price_min=150,
        price_max=15000,
        price_must_end_with="4",
        field_rules_json={
            "year": {"level": "shop_recommended"},
            "title": {"level": "shop_required"},
        },
    )
    session.add_all([user, account, profile])
    await session.commit()
    return user, account, profile


async def seed_accounts_and_profiles(
    session: AsyncSession,
) -> tuple[User, OzonAccount, OzonAccount, dict[str, CategoryProfile]]:
    """Seed employee, 2 Ozon accounts (`TS` test + `MN` second shop with override), and 5 categories."""
    user = User(name="Анна", role="manager")
    ts_account = OzonAccount(
        code="TS",
        name="Тестовый кабинет",
        color_hex="#2563EB",
        is_test=True,
        client_id_env="OZON_TEST_CLIENT_ID",
        api_key_env="OZON_TEST_API_KEY",
        vat_rate="0",
        auto_action_enabled="DISABLED",
        old_price_enabled=True,
        old_price_markup_pct=25,
    )
    mn_account = OzonAccount(
        code="MN",
        name="Основной магазин",
        color_hex="#16A34A",
        is_test=False,
        client_id_env="OZON_MAIN_CLIENT_ID",
        api_key_env="OZON_MAIN_API_KEY",
        vat_rate="0",
        auto_action_enabled="DISABLED",
        old_price_enabled=True,
        old_price_markup_pct=40,
        profile_overrides_json={
            "CS": {"sku_code": "MC"},
        },
    )
    profiles = {
        "BK": CategoryProfile(
            category_code="BK",
            sku_code="BK",
            display_name="Книги",
            ozon_category_id=200001485,
            ozon_type_id=971445087,
        ),
        "MG": CategoryProfile(
            category_code="MG",
            sku_code="MG",
            display_name="Журналы",
            ozon_category_id=200001485,
            ozon_type_id=971445088,
        ),
        "VN": CategoryProfile(
            category_code="VN",
            sku_code="VN",
            display_name="Винил",
            ozon_category_id=46590429,
            ozon_type_id=971888493,
        ),
        "CS": CategoryProfile(
            category_code="CS",
            sku_code="CS",
            display_name="Аудиокассеты",
            ozon_category_id=46590429,
            ozon_type_id=392547272,
        ),
        "CD": CategoryProfile(
            category_code="CD",
            sku_code="CD",
            display_name="Диски",
            ozon_category_id=46590429,
            ozon_type_id=392547272,
        ),
    }
    session.add_all([user, ts_account, mn_account, *profiles.values()])
    await session.commit()
    return user, ts_account, mn_account, profiles


async def seed_item_and_account(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[str, int]:
    """Seed a minimal TS account, BK profile, and Item in a fresh session."""
    async with factory() as session:
        account = OzonAccount(
            code="TS",
            name="Test Shop",
            color_hex="#2563EB",
            is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID",
            api_key_env="OZON_TEST_API_KEY",
        )
        profile = CategoryProfile(
            category_code="BK",
            sku_code="BK",
            display_name="Книги",
            ozon_category_id=200001485,
            ozon_type_id=971445087,
        )
        session.add_all([account, profile])
        await session.flush()

        item = Item(
            category_code="BK",
            title="Тестовая книга для бэкапа и очереди",
            base_title="Тестовая книга для бэкапа и очереди",
        )
        session.add(item)
        await session.commit()
        return item.id, account.id


async def create_item_with_listing(
    session: AsyncSession,
    *,
    account_id: int,
    category_code: str = "BK",
    title: str | None = None,
    created_by: int | None = None,
    price: int | None = None,
    old_price: int | None = None,
    workflow_status: str = "draft",
    ozon_product_id: int | None = None,
    offer_id: str | None = None,
    ozon_status: str = "draft",
    commit: bool = True,
) -> Item:
    """Create an `Item` and attach an `OzonListing` for `account_id`."""
    item = Item(
        category_code=category_code,
        title=title,
        price=price,
        old_price=old_price,
        workflow_status=workflow_status,
        created_by=created_by,
    )
    session.add(item)
    await session.flush()
    session.add(
        OzonListing(
            item_id=item.id,
            account_id=account_id,
            ozon_product_id=ozon_product_id,
            offer_id=offer_id,
            ozon_status=ozon_status,
        )
    )
    if commit:
        await session.commit()
    return item

