# ARCHITECTURE.md — Техническая архитектура (MVP → v2/v3)

> **Статус:** Черновик v1.0, утверждённый до разведки Ozon API. После выполнения Шага 1 (`scripts/probe_ozon.py` против 4-го тестового кабинета) уточнить реальные ID категорий/атрибутов, поведение `images`, `old_price`, права ключа на `unarchive`/`update/offer-id` и объёмы словарей Ozon.

---

## 1. Высокоуровневая схема и режим запуска

- **Монолитный локальный сервис на одном порту (`0.0.0.0:8000`):**
  - Backend: **Python 3.12 + FastAPI** (управление пакетами через `uv` + `uv.lock`).
  - Frontend: **React + TypeScript + Tailwind CSS (Vite)**. В dev-режиме — Vite dev server с proxy на `:8000`; в рабочем режиме (`prod/pilot`) — собранная статика `frontend/dist/` раздаётся самим FastAPI со стандартным SPA fallback (`index.html`). Node.js на рабочем Windows-ПК не требуется.
  - Типобезопасность: TypeScript-типы API автогенерируются из `/openapi.json` FastAPI.
- **Запуск в один клик:**
  - macOS: `start.command` (запускает сервер под `caffeinate -i`, чтобы MacBook не засыпал в ходе смены).
  - Windows: `start.bat` (однократное разрешение порта `8000` в брандмауэре).
  - При старте сервер определяет локальный IP в Wi-Fi, выводит в консоль и на экран ПК **QR-код** (`http://<local-ip>:8000`) для мгновенного открытия с телефона.
- **Доступ и контекст смены:**
  - Лёгкая аутентификация: ввод `APP_PIN` (из `.env`) + выбор имени сотрудника из `users` → HttpOnly cookie на 30 дней.
  - Глобальный переключатель активного кабинета Ozon с **цветной шапкой** (`ozon_accounts.color_hex`), визуально исключающей работу не в том магазине.

---

## 2. Предлагаемая структура репозитория

```text
second-hand-studio/
├── AGENTS.md
├── pyproject.toml
├── uv.lock
├── .env.example
├── .gitignore
├── start.command                # Запуск на macOS (с caffeinate)
├── start.bat                    # Запуск на Windows
├── scripts/
│   └── probe_ozon.py            # Шаг 1: разведка 4-го тестового кабинета Ozon
├── backend/
│   ├── main.py                  # Точка входа FastAPI, SPA static, lifespan (recovery + backup)
│   ├── config.py                # Pydantic Settings из .env
│   ├── db/
│   │   ├── session.py           # Async engine, SQLite PRAGMA hooks, session factory
│   │   ├── models.py            # SQLAlchemy 2.0 ORM-модели
│   │   ├── search.py            # SearchRepository (SQLite FTS5 → будущий PostgreSQL tsvector)
│   │   └── migrations/          # Alembic migrations
│   ├── api/                     # FastAPI routers (auth, items, photos, ozon, dictionaries, settings, jobs)
│   ├── services/
│   │   ├── media.py             # HEIC→JPEG, EXIF, thumbs/ai-copies, SHA-256, MediaPublisher adapter
│   │   ├── sku.py               # Генерация и проверка артикулов, сводка для Excel
│   │   ├── recognition.py       # Конвейер: zxing-cpp → ISBN DBs → Vision/LLM → merge
│   │   ├── ai_adapter.py        # OpenAI-совместимый адаптер (AI_BASE_URL, AI_PROXY_URL, ai_usage_log)
│   │   ├── dictionaries.py      # Гибридный кэш, RapidFuzz, защита однофамильцев, negative cache 60d
│   │   ├── ozon_client.py       # Асинхронный httpx-клиент Ozon Seller API + маппер ошибок на русский
│   │   ├── ozon_sync.py         # Первичный импорт и синхронизация каталога, автонаполнение кэша словарей
│   │   ├── upload_restore.py    # Выгрузка по task_id, чекпоинты restore_stage, защита live-фото
│   │   ├── worker.py            # Постоянная фоновая очередь на таблице background_jobs
│   │   └── backup.py            # Ежедневный горячий бэкап SQLite (VACUUM INTO)
│   └── tests/                   # pytest (фикстуры из docs/ozon-samples/)
├── frontend/                    # React + TypeScript + Tailwind (Vite)
├── data/                        # В .gitignore: app.db, uploads/, backups/
└── docs/
    ├── SPEC.md
    ├── ARCHITECTURE.md
    ├── PLAN.md
    ├── DECISIONS.md
    ├── ozon-samples/
    └── notes/
```

---

## 3. База данных (SQLAlchemy 2.0 Async + Alembic)

### 3.1. Защита SQLite и переносимость на PostgreSQL
- При каждом соединении SQLite выполняются:
  - `PRAGMA journal_mode=WAL;`
  - `PRAGMA busy_timeout=5000;`
  - `PRAGMA foreign_keys=ON;`
- Короткие транзакции: **никаких сетевых вызовов внутри открытой транзакции БД**.
- Счётчик артикулов инкрементируется в явной короткой транзакции (`BEGIN IMMEDIATE` на SQLite / `SELECT ... FOR UPDATE` на PostgreSQL).
- Конкурентное редактирование: оптимистическая блокировка по колонке `items.version` (HTTP `409 Conflict` при рассинхроне).
- Переносимость: стандартные типы SQLAlchemy (UUID как строка 36 символов, даты UTC, JSON), без SQLite-диалекта в ORM. Поиск изолирован в `SearchRepository`.

### 3.2. Схема таблиц (нейтральное ядро + модули Ozon/ИИ)

1. **`users`** — лёгкий список сотрудников для фиксации авторства:
   - `id`, `name`, `role` (`manager` / `owner` / `admin`), `is_active`, `created_at`.

2. **`items`** — нейтральное ядро физического товара (не зависит от Ozon):
   - `id` (UUID PK), `category_code` (`BK`, `MG`, `VN`, `CS`, `CD`), `title`, `base_title` (чистое название без авто-пометки `(дефект)`).
   - **Цена (строго ручной ввод):** `price` (integer, RUB, nullable), `old_price` (integer, RUB, nullable).
   - **Габариты и вес:** `length_mm`, `width_mm`, `height_mm`, `weight_g`, `dimensions_include_packaging` (bool, default `False`; `True` для импортированных с Ozon против двойного `+10 мм / +30 г`).
   - **Комплекты и состояние:** `is_bundle` (bool), `bundle_count` (int, default 1), `defect_chips_json` (выбранные чипы), `defect_notes` (ручной комментарий), `has_defect` (bool).
   - **Тексты:** `annotation_plot` (чистый блок от ИИ), `annotation_final` (собранная аннотация).
   - **Защита ручного ввода:** `manual_locks_json` (список полей, отредактированных человеком — не затираются при слиянии/перераспознавании в режиме по умолчанию).
   - **Жизненный цикл и задел под v3 (общий склад):**
     - `workflow_status` (`draft` / `recognizing` / `review` / `error` / `ozon_processing` / `ozon_needs_photos` / `ready` / `archived`).
     - `review_confirmed` (bool — подтверждение жёлтых предупреждений для строгого режима пакетной выгрузки).
     - `stock_status` (`in_stock` / `sold` / `written_off`, default `in_stock`).
     - `storage_location` (`ozon_warehouse` / `offline_hall` / `shared`, default `ozon_warehouse`).
     - `hall_external_id` (nullable, indexed — связка с базой офлайн-зала в v3).
   - **Гибкость, поиск, аудит:** `extra_attributes_json`, `search_text` (нормализованный нижний регистр, `ё→е`), `version` (int), `created_by` (FK `users`), `deleted_at` (soft delete), `created_at`, `updated_at`.

3. **`book_details`** (1-к-1 с `items`, `item_id` PK/FK) — ключевые «вечные» поля книг:
   - `authors_json` (список строк + сопоставленных ID), `publisher`, `year` (int), `isbn_clean` (indexed, non-unique, только цифры 10/13), `isbn_formatted`, `pages` (int), `print_run` (int), `binding`, `series`, `translators_json`, `illustrators_json`, `language`, `genre`, `age_restriction`.
   - *(В будущем миграциями добавляются `vinyl_details`, `magazine_details`, `media_details`; в MVP редкие/категорийные поля не-книг покрываются `extra_attributes_json`.)*

4. **`item_raw_snapshots`** (1-к-1 с `items`, изолированные тяжёлые JSON-слепки, чтобы `items` оставалась быстрой):
   - `item_id` (PK/FK), `raw_ozon_payload` (JSON), `ai_raw_json` (JSON), `isbn_raw_json` (JSON), `ai_warnings_json` (JSON), `last_ai_photos_hash` (SHA-256 набора фото последнего прогона ИИ), `updated_at`.

5. **`item_photos`** — локальные и удалённые фото:
   - `id` (UUID PK), `item_id` (FK `items`, **nullable** — задел под общую ленту «Входящие» в v2).
   - `local_path` (относительный путь к JPEG 92%), `thumb_path` (~400 px), `ai_path` (~1600 px), `remote_url` (CDN-ссылка Ozon в MVP / постоянный S3 URL в v2).
   - `photo_role` (`raw_source` / `ozon_ready` / `ozon_remote`).
   - **Задел под v2:** `slot_type` (nullable), `sort_order` (int), `taken_at` (EXIF timestamp), `edit_recipe_json` (nullable JSON для недеструктивного редактора).
   - `sha256` (дедупликация и расчёт отпечатка пачки), `is_cover` (bool), `created_at`.

6. **`ozon_accounts`** — 4 кабинета Ozon (без секретов в БД!):
   - `id`, `code` (2 буквы, например `TS`), `name`, `color_hex`, `is_test` (bool), `client_id_env`, `api_key_env`, `vat_rate` (default `"0"` / «Не облагается»), `old_price_enabled` (bool), `old_price_markup_pct` (int, например `25`).

7. **`ozon_listings`** — привязка товара к кабинету Ozon:
   - `id`, `item_id` (FK), `account_id` (FK), `ozon_product_id` (nullable), `offer_id` (nullable до присвоения), `pending_offer_id` (для двухфазной смены артикула при восстановлении).
   - `ozon_status` (`draft` / `active` / `archived` / `processing` / `error`).
   - `last_task_id`, `restore_stage` (`none` / `unarchived` / `offer_id_updated` / `attributes_updated`), `last_error_json`, `synced_at`, `created_at`, `updated_at`.
   - `UNIQUE (account_id, offer_id)` (для непустых `offer_id`).

8. **`sku_counters`** и **`sku_history`**:
   - `sku_counters`: `(account_code, category_code)` PK, `last_number` (int), `updated_at`.
   - `sku_history`: `id`, `item_id`, `account_id`, `old_offer_id` (indexed для поиска), `new_offer_id`, `changed_at`.

9. **`category_profiles`** — редактируемые настройки категорий (без хардкода в коде):
   - `category_code` PK, `display_name`, `ozon_category_id`, `ozon_type_id`, `template_image_url`.
   - `packaging_mm` (default 10), `packaging_g` (default 30), `size_presets_json`, `price_presets_json`, `price_min`, `price_max`, `price_must_end_with` (default `"4"`).
   - `defect_chips_json`, `title_rules_json` (включая правило пометки `(дефект)` и лимит символов), `annotation_template`, `bundle_prompt_template`, `constants_json`, `fallbacks_json` (`fallback_value` / `fallback_dictionary_id`), `append_missing_attrs_to_annotation` (bool, default `False`), `max_photos_single` (default 8), `max_photos_bundle` (default 15).

10. **Справочники Ozon (с привязкой к категории, общие для 4 кабинетов):**
    - `ozon_dictionary_cache`: `(ozon_category_id, ozon_type_id, attribute_id, dictionary_value_id)`, `value_text`, `normalized_text`, `used_in_shop` (bool — приоритет значений из своих карточек), `updated_at`.
    - `ozon_dictionary_misses` (отрицательный кэш): `(ozon_category_id, ozon_type_id, attribute_id, normalized_query)`, `checked_at` (TTL 60 дней).
    - `aliases`: `(ozon_category_id, attribute_id, normalized_source_text)` → `dictionary_value_id`, `resolved_text`, `is_stale` (bool — самолечение при отказе Ozon).

11. **`background_jobs`** — персистентная очередь задач в БД:
    - `id`, `job_type` (`recognize_item` / `ozon_upload` / `ozon_restore` / `ozon_poll_task` / `ozon_catalog_sync`), `item_id`, `account_id`, `payload_json` (включает `photos_hash` для защиты от устаревших ответов ИИ), `status` (`queued` / `running` / `done` / `failed` / `cancelled`), `attempts`, `error_message`, `created_at`, `started_at`, `finished_at`.
    - При старте сервера все задачи в статусе `running` (прерванные закрытием ноутбука) автоматически переводятся в `queued` или `failed` с кнопкой повтора.

12. **`work_log`** и **`ai_usage_log`**:
    - `work_log`: `id`, `user_id`, `item_id`, `account_id`, `operation_type` (`create` / `restore`), `offer_id`, `created_at` (тихий сбор истории под будущий автоподсчёт выработки в v3).
    - `ai_usage_log`: `id`, `item_id`, `model`, `prompt_tokens`, `completion_tokens`, `estimated_cost_usd`, `status`, `created_at`.

13. **Полнотекстовый поиск (`items_fts`):** виртуальная таблица SQLite FTS5, синхронизируемая с `items.search_text` (нормализованный текст с `ё→е`). Приоритет поиска: точное совпадение `isbn_clean` / `offer_id` / `sku_history.old_offer_id` → FTS5 по словам в любом порядке → запасной проход `RapidFuzz` при опечатках.

---

## 4. Медиа-пайплайн и адаптер `MediaPublisher`

- **Пофайловая загрузка:** React отправляет выбранные фото по 1–2 файла по очереди с прогрессом и повтором при обрыве Wi-Fi.
- **Нормализация (вне event loop, семафор = 2):**
  1. Атомарная запись во временный файл → декодирование (`pillow-heif` + `Pillow`) → чтение EXIF `taken_at` → физический поворот по EXIF.
  2. Сохранение в `data/uploads/{YYYY-MM}/{item_uuid}/`: `orig_XX.jpg` (JPEG 92%), `thumb_XX.jpg` (~400 px), `ai_XX.jpg` (~1600 px).
  3. Расчёт `sha256` (отсечение дублей в рамках карточки).
- **Перенос фото:** поддерживается перемещение снимка в другую открытую карточку или выделение в новый черновик без повторной загрузки.
- **Заменяемый адаптер `MediaPublisher`:**
  - Интерфейс: `get_public_image_urls(item, profile, mode) -> list[str]`.
  - **MVP (`TemplateUrlPublisher`):** возвращает `[profile.template_image_url]` для новых карточек и первичного вывода из архива.
  - **v2 (`S3MediaPublisher`):** загружает обработанные файлы `ozon_ready` в российский S3 (Selectel / Timeweb / Yandex) через `boto3` и дописывает шаблонное предупреждение — без изменения остального кода.
- **Старые фото из Ozon:** не скачиваются на диск; хранятся только CDN-ссылки (`photo_role = "ozon_remote"`).

---

## 5. Конвейер распознавания и слияния данных

Запускается в `background_jobs` (лимит параллельности: 2–3 задачи) по кнопке «Распознать»:
1. **Локальный штрих-код (`zxing-cpp`, ~0.2 сек):** фильтрация строго по книжным префиксам `978`/`979` + валидация контрольной цифры + конвертация ISBN-10 ↔ ISBN-13. Если найдено несколько разных ISBN — сохраняются все с выбором главного/раскладкой для комплекта.
2. **Поиск по ISBN (таймаут 3–4 сек):** локальная БД (баннер «Найдено в архиве/базе») → Google Books / OpenLibrary.
3. **Vision + LLM (один комбинированный запрос):** сжатые фото `ai_XX.jpg` (до 8 для одной книги / до 15 для комплекта) + справка из баз + правила `category_profiles` → строгий JSON (`Structured Outputs` + Pydantic): атрибуты, текстовый ISBN с титула, `annotation_plot` (или общая аннотация комплекта), предложенные дефекты, `warnings` по качеству фото.
   - Жёсткий запрет на заполнение `price` и на додумывание сюжета (`null` вместо догадок).
   - До 2 автоповторов (2 сек → 5 сек) при сетевых сбоях/429.
   - Сверка `photos_hash` перед записью результата: устаревшие ответы при изменении состава фото отбрасываются.
   - Контроль бюджета: проверка дневного лимита `AI_DAILY_REQUEST_LIMIT` и предупреждение при повторном прогоне того же `photos_hash`.
   - Лёгкая кнопка **«Пересобрать аннотацию»** — текстовый запрос без повторной отправки фото.
4. **Слияние и сборка:**
   - Приоритет: `Человек (manual_locks)` → `Фото экземпляра` → `Базы (только пустые поля + подсказка конфликта)`.
   - Снятие «замка» происходит автоматически при очистке поля; доступна кнопка «Вернуть вариант ИИ».
   - При перераспознавании: выбор «Заменить данные ИИ/баз, сохранить ручной ввод» (по умолчанию) или «Перезаписать всё текстом с нуля» (цену, вес и габариты ИИ не трогает никогда).
   - Пометка `(дефект)` в названии (с живым счётчиком символов) и шаблонная часть аннотации собираются детерминированно кодом из `category_profiles`.

---

## 6. Справочники Ozon, выгрузка и восстановление

### 6.1. Подбор `dictionary_value_id` (для каждого соавтора/значения отдельно)
1. `aliases` (личные синонимы; при отказе Ozon помечаются `is_stale=True`).
2. `ozon_dictionary_cache` — сначала строки с `used_in_shop=True` (автонаполняются при импорте и синхронизации каталога Ozon), затем остальные закэшированные словари. Нормализация (`ё→е`, перестановка «Фамилия Имя», транслит) + `RapidFuzz`: `≥ 95%` → зелёное, `75–94%` → жёлтое со списком кандидатов. **Защита от однофамильцев:** для людей (авторы, переводчики, иллюстраторы) при разных инициалах никогда не ставится зелёный автоматически.
3. Точечный поиск через Ozon API (для гигантских словарей) с сохранением найденного ID в `ozon_dictionary_cache`.
4. `ozon_dictionary_misses` (отрицательный кэш, TTL 60 дней): если значения нет — запоминается дата `checked_at`; через 60 дней перепроверяется автоматически; снимается сразу при синхронизации каталога, ручном выборе или по кнопке «Проверить снова».
5. Итог при отсутствии: для обязательного поля — `fallback_dictionary_id` (жёлтое) или красная ошибка; для необязательного — пропуск (плюс опциональный переключатель дописывания в аннотацию без дубля текста).

### 6.2. Выгрузка, `task_id` и защита живых фото
- **Светофор валидации (Pydantic):** красные ошибки блокируют отправку; жёлтые предупреждения не блокируют одиночную выгрузку, но в массовой выгрузке «Выбрать все готовые» действует **строгий режим** — попадают только полностью зелёные или лично подтверждённые (`review_confirmed=True`) карточки.
- **Пакетная выгрузка:** отправка через `background_jobs` по одной карточке с паузами (защита от HTTP 429), изоляция ошибок.
- **Опрос `task_id`:** `3 → 10 → 30 сек`. Если через 30 сек Ozon ещё обрабатывает — статус `ozon_processing`, фоновый опрос раз в 2 минуты (до 15 мин) + ручная кнопка «Проверить статус».
- **Расшифровка ошибок:** сопоставление кодов ошибок Ozon с `attribute_id` и подсветка проблемного поля на русском + спойлер «Техдетали» (сырой JSON).
- **Правка карточки в статусе `ready`:** предварительный точечный запрос карточки с Ozon для получения актуальных живых фото (либо обновление без поля `images`, если подтвердится на Шаге 1); при пустом/шаблонном ответе API отправка останавливается с предупреждением.

### 6.3. Пошаговое «Восстановление» с чекпоинтами
1. При открытии архивной карточки переменные поля (цена, дефекты, название, аннотация) принудительно подсвечиваются жёлтым; `dimensions_include_packaging=True`.
2. Пересчёт `old_price` по формуле `ozon_accounts` от новой цены (учитывая минимальные пороги Ozon из Шага 1).
3. Три шага с сохранением `restore_stage` после каждого успеха:
   - `unarchived`: вывод из архива (`product/unarchive`).
   - `offer_id_updated`: смена старого артикула через `product/update/offer-id` (только если не соответствует стандарту), запись в `sku_history`.
   - `attributes_updated`: обновление атрибутов, цены, `old_price` и замена старых фото прошлого экземпляра на `[template_image_url]`.
4. При сбое на любом шаге повтор идёт строго с места падения (`restore_stage`), без повторной разархивации и повторного сдвига счётчика артикулов.
5. Если Ozon API возвращает невосстановимый отказ на смену старого `offer_id` или древней категории — показывается запасная кнопка **«Создать новую карточку на основе архивной с новым артикулом»**.

---

## 7. Надёжность и бэкапы
- При первом запуске сервера за день (если последнему бэкапу > 24 часов) выполняется безопасный горячий бэкап SQLite через `VACUUM INTO` в `data/backups/app_YYYY-MM-DD.db` (хранятся последние 14 копий, плюс кнопка «Скачать бэкап» в настройках).
- Сырые фото `data/uploads/` в MVP хранятся только локально; перенос готовых фото в постоянный S3 запланирован на v2.
- Автосохранение на фронтенде: `PATCH` с debounce, однополосная очередь отправки (без гонок запросов) + временный буфер в `localStorage` при обрыве Wi-Fi.
