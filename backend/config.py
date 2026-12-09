"""Application configuration loaded from environment variables and .env."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FRONTEND_DIST_DIR = PROJECT_ROOT / "frontend" / "dist"


class Settings(BaseSettings):
    """Typed application settings matching .env.example."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Основные настройки приложения
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    app_pin: str = ""
    app_secret_key: str = ""
    app_timezone: str = "Europe/Moscow"
    database_url: str = "sqlite+aiosqlite:///./data/app.db"
    data_dir: Path = Path("./data")
    backup_keep_count: int = 14

    # Ozon Seller API (4-й тестовый и боевые кабинеты)
    ozon_test_client_id: str = ""
    ozon_test_api_key: str = ""

    ozon_main_client_id: str = ""
    ozon_main_api_key: str = ""
    ozon_owner1_client_id: str = ""
    ozon_owner1_api_key: str = ""
    ozon_owner2_client_id: str = ""
    ozon_owner2_api_key: str = ""

    # Адаптер ИИ (Vision + LLM, OpenAI-совместимый формат)
    google_books_api_key: str = ""
    ai_provider: str = "openai_compatible"
    ai_api_key: str = ""
    ai_model: str = "gemini-3.1-flash-lite"
    ai_base_url: str = ""
    ai_proxy_url: str = ""
    ai_daily_request_limit: int = 200
    ai_max_concurrent_jobs: int = 2

    # Лимиты медиа и справочников
    media_max_concurrent_jobs: int = 2
    ozon_negative_cache_ttl_days: int = 60

    @property
    def resolved_data_dir(self) -> Path:
        """Return absolute path to DATA_DIR (relative paths resolved from project root)."""
        if self.data_dir.is_absolute():
            return self.data_dir
        return (PROJECT_ROOT / self.data_dir).resolve()


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()

