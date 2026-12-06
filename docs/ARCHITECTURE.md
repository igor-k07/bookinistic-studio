# ARCHITECTURE.md — Техническая архитектура (MVP → v2/v3)

> **Статус:** Черновик v1.0, утверждённый до разведки Ozon API. После выполнения Шага 1 (`scripts/probe_ozon.py` против 4-го тестового кабинета) уточнить реальные ID категорий/атрибутов, поведение `images`, `old_price`, права ключа на `unarchive`/`update/offer-id` и объёмы словарей Ozon.

---

## 1. Высокоуровневая схема и режим запуска

- **Монолитный локальный сервис на одном порту (`0.0.0.0:8000`):**
  - Backend: **Python 3.12 + FastAPI** (управление пакетами через `uv` + `uv.lock`).
  - Frontend: **React + TypeScript + Tailwind CSS (Vite)**. В dev-режиме — Vite dev server с proxy на `:8000`; в рабочем режиме (`prod/pilot`) — собранная статика `frontend/dist/` раздаётся самим FastAPI со строгим SPA fallback (`index.html`):
    - префиксы `/api/*` и `/media/*` никогда не попадают в SPA fallback (возвращают честный HTTP `404`);
    - `index.html` всегда отдаётся с `Cache-Control: no-cache, no-store, must-revalidate` (исключает залипание старых бандлов в iOS Safari), а `/assets/*` — с `immutable`;
    - путь к файлу проверяется через `resolved.is_relative_to(dist_dir)` против path traversal.
  - **Доставка на офисный Windows-ПК без Node.js:** скрипт `scripts/build_release.py` на Mac собирает релизный бандл (с готовым `frontend/dist`), который разворачивается/обновляется на Windows в 1 клик.
  - Типобезопасность: TypeScript-типы API генерируются из `app.openapi()` FastAPI через `openapi-typescript` (`npm run generate:api`, без необходимости поднимать сервер).
- **Запуск в один клик и защита от ОС-ловушек:**
  - macOS: `start.command` (запускает сервер под `caffeinate -i`, чтобы MacBook не засыпал в ходе смены).
  - Windows: `start.bat` (`chcp 65001` + `PYTHONUTF8=1`, разовая настройка правила брандмауэра для порта `8000` и проверка наличия Microsoft VC++ Redistributable x64 под `zxing-cpp`); при старте процесса Python через `ctypes` запрещает уход ПК в сон (`SetThreadExecutionState`) и отключает `QuickEdit Mode` консоли (чтобы случайный клик мышкой по окну не замораживал Uvicorn).
  - При старте сервер определяет все локальные LAN IPv4 (`192.168.*` / `10.*`), игнорируя виртуальные адаптеры VPN, и выводит в консоль и на экран ПК **QR-код** (`http://<local-ip>:8000`) с переключателем IP при наличии нескольких сетей.
- **Доступ и контекст смены:**
  - Лёгкая аутентификация: ввод `APP_PIN` (из `.env`) + выбор имени сотрудника из `users` → HMAC-подписанная (`APP_SECRET_KEY`, с автогенерацией в `DATA_DIR/.secret_key`, если пусто) HttpOnly cookie на 30 дней.
  - Глобальный переключатель активного кабинета Ozon с **цветной шапкой** (`ozon_accounts.color_hex`). В MVP действует правило **«1 экземпляр = 1 кабинет со старта»**: черновик сразу получает запись в `ozon_listings` (`ozon_status='draft'`) для выбранного кабинета (с правом переноса в другой кабинет до первой выгрузки), а рабочие списки изолированы по активному магазину.

---

## 2. Предлагаемая структура репозитория

```text
bookinistic-studio/
├── AGENTS.md
├── pyproject.toml
├── uv.lock
├── .env.example
├── .gitignore
├── start.command                # Запуск на macOS (с caffeinate)
├── start.bat                    # Запуск на Windows (UTF-8, без сна и QuickEdit)
├── scripts/
│   ├── export_openapi.py        # Выгрузка OpenAPI JSON из app.openapi() для генерации TS-типов
│   ├── probe_ozon.py            # Шаг 1: разведка 4-го тестового кабинета Ozon
│   └── build_release.py         # Сборка релизного бандла с готовым frontend/dist для Windows
├── backend/
│   ├── main.py                  # Точка входа FastAPI, SPA static, lifespan (recovery + backup)
│   ├── config.py                # Pydantic Settings из .env (APP_*, DATABASE_URL, DATA_DIR, OZON_*, AI_*, лимиты)
│   ├── db/
│   │   ├── session.py           # Async engine, SQLite PRAGMA hooks, диалектные хелперы, session factory
│   │   ├── models.py            # SQLAlchemy 2.0 ORM-модели
│   │   ├── search.py            # SearchRepository (SQLite FTS5 → будущий PostgreSQL tsvector)
│   │   └── migrations/          # Alembic migrations
│   ├── api/                     # FastAPI routers (auth, items, photos, ozon, dictionaries, settings, jobs)
│   ├── services/
│   │   ├── media.py             # HEIC→JPEG, EXIF, thumbs/ai-copies, SHA-256, MediaPublisher adapter
│   │   ├── sku.py               # Генерация артикулов, пулы для Excel, пакетная проверка в Ozon, сводка смены
│   │   ├── templates.py         # Детерминированная сборка заголовка (дефект) и annotation_final
│   │   ├── recognition.py       # Конвейер: zxing-cpp → ISBN DBs → Vision/LLM → merge
│   │   ├── ai_adapter.py        # OpenAI-совместимый адаптер (AI_BASE_URL, AI_PROXY_URL, Structured Outputs, ai_usage_log)
│   │   ├── dictionaries.py      # Гибридный кэш, RapidFuzz, защита однофамильцев, negative cache 60d
│   │   ├── ozon_client.py       # Асинхронный httpx-клиент Ozon Seller API + маппер ошибок на русский
│   │   ├── ozon_sync.py         # Первичный импорт и синхронизация каталога, автопереход ozon_needs_photos → ready
│   │   ├── upload_restore.py    # Выгрузка по task_id, идемпотентный restore_stage, защита live-фото
│   │   ├── worker.py            # Постоянная фоновая очередь на таблице background_jobs
│   │   └── backup.py            # Ежедневный горячий бэкап SQLite (VACUUM INTO)
│   └── tests/                   # pytest (фикстуры из docs/ozon-samples/)
├── frontend/                    # React + TypeScript + Tailwind (Vite + openapi-typescript)
├── data/                        # DATA_DIR (в .gitignore): app.db, .secret_key, uploads/, backups/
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

### 3.1. Защита SQLite, конкурентность и переносимость на PostgreSQL
- При каждом соединении SQLite выполняются:
  - `PRAGMA journal_mode=WAL;`
  - `PRAGMA busy_timeout=5000;`
  - `PRAGMA foreign_keys=ON;`
- Короткие транзакции: **никаких сетевых вызовов внутри открытой транзакции БД**.
- Диалектные операции изолированы за проверкой движка: инкремент счётчика артикулов идёт через `BEGIN IMMEDIATE` на SQLite / `SELECT ... FOR UPDATE` на PostgreSQL; горячий бэкап `VACUUM INTO` выполняется только для SQLite.
- **Попольный `PATCH` без ложных конфликтов с фоновыми задачами:** `PATCH /api/items/{id}` передаёт только изменённые пользователем поля (`dirty_fields`) + `base_version`. Фоновый воркер (`recognize_item` / `ozon_poll_task`) в финальной короткой транзакции перечитывает актуальный `manual_locks_json` и пишет только в незалоченные поля. Если `version` вырос из-за фоновой задачи, `PATCH` применяет поля пользователя поверх свежей версии (записывая их в `manual_locks_json`) и возвращает новый `version` без `409`; HTTP `409 Conflict` отдаётся только при пересечении правок одного и того же поля между двумя клиентами или во время активной отправки в Ozon. Любая правка, порождающая жёлтое предупреждение, сбрасывает `review_confirmed = False`.
- Переносимость: стандартные типы SQLAlchemy (UUID как строка 36 символов, даты UTC + расчёт смен/лимитов по `APP_TIMEZONE`, JSON), пути файлов строго `rel_path.as_posix()`. Поиск изолирован в `SearchRepository`.

### 3.2. Схема таблиц (нейтральное ядро + модули Ozon/ИИ)

1. **`users`** — лёгкий список сотрудников для фиксации авторства:
   - `id`, `name`, `role` (`manager` / `owner` / `admin`), `is_active`, `created_at`.

2. **`items`** — нейтральное ядро физического товара (не зависит от Ozon):
   - `id` (UUID PK), `category_code` (`BK`, `MG`, `VN`, `CS`, `CD`), `title`, `base_title` (чистое название без авто-пометки `(дефект)`).
   - **Цена (строго ручной ввод):** `price` (integer, RUB, nullable), `old_price` (integer, RUB, nullable; пересчитывается по правилам привязанного `ozon_accounts`).
   - **Габариты и вес:** `length_mm`, `width_mm`, `height_mm`, `weight_g`, `dimensions_include_packaging` (bool, default `False`; `True` для импортированных с Ozon против двойного `+10 мм / +30 г`). Для комплектов замеряется вся стопка целиком с однократной надбавкой упаковки.
   - **Комплекты и состояние:** `is_bundle` (bool), `bundle_count` (int, default 1), `defect_chips_json` (выбранные чипы), `defect_notes` (ручной комментарий), `has_defect` (bool).
   - **Тексты:** `annotation_plot` (чистый блок от ИИ/человека), `annotation_final` (собранная аннотация).
   - **Защита ручного ввода и метаданные полей:**
     - `manual_locks_json` (список полей, отредактированных человеком — не затираются при слиянии/перераспознавании в режиме по умолчанию).
     - `field_meta_json` (маппинг по полям: выбранный `dictionary_value_id`, статус светофора `green`/`yellow`/`red`, подсказки конфликтов «Фото vs Базы» и флаги обязательной жёлтой ревизии при восстановлении).
   - **Жизненный цикл и задел под v3 (общий склад):**
     - `workflow_status` (`draft` / `recognizing` / `review` / `error` / `ozon_processing` / `ozon_needs_photos` / `ready` / `archived`; тип ошибки детализируется через `ozon_listings.ozon_status` и `item_raw_snapshots`).
     - `review_confirmed` (bool — подтверждение жёлтых предупреждений для строгого режима пакетной выгрузки).
     - `stock_status` (`in_stock` / `sold` / `written_off`, default `in_stock`).
     - `storage_location` (`ozon_warehouse` / `offline_hall` / `shared`, default `ozon_warehouse`).
     - `hall_external_id` (nullable, indexed — связка с базой офлайн-зала в v3).
   - **Гибкость, поиск, аудит:** `extra_attributes_json`, `search_text` (нормализованный нижний регистр, `ё→е`, включая все найденные ISBN), `version` (int), `created_by` (FK `users`), `deleted_at` (soft delete), `created_at`, `updated_at`. Индекс: `(deleted_at, workflow_status, created_at)`.

3. **`book_details`** (1-к-1 с `items`, `item_id` PK/FK) и **`item_isbns`** (1-ко-многим с `items`):
   - `book_details`: `authors_json` (список строк + сопоставленных ID), `publisher`, `year` (int), `isbn_clean` (indexed, non-unique, главный выбранный ISBN для Ozon), `isbn_formatted`, `pages` (int), `pages_breakdown_json` (nullable JSON со слагаемыми страниц по томам для встроенного сумматора комплектов), `print_run` (int), `binding`, `series`, `translators_json`, `illustrators_json`, `language`, `genre`, `age_restriction`.
   - `item_isbns`: `id`, `item_id` (FK `items`), `isbn_clean` (indexed — позволяет найти комплект по любому распознанному тому), `isbn_formatted`, `is_primary` (bool), `source` (`barcode` / `ocr` / `manual`). В атрибут Ozon уходит `is_primary`, в текст аннотации лишние ISBN не дописываются.
   - *(В будущем миграциями добавляются `vinyl_details`, `magazine_details`, `media_details`; в MVP редкие/категорийные поля не-книг покрываются `extra_attributes_json`.)*

4. **`item_raw_snapshots`** (1-к-1 с `items`, изолированные тяжёлые JSON-слепки, чтобы `items` оставалась быстрой):
   - `item_id` (PK/FK), `raw_ozon_payload` (JSON), `ai_raw_json` (JSON), `isbn_raw_json` (JSON), `ai_warnings_json` (JSON), `last_ai_photos_hash` (SHA-256 набора фото последнего прогона ИИ), `updated_at`.

5. **`item_photos`** — локальные и удалённые фото:
   - `id` (UUID PK), `item_id` (FK `items`, **nullable** — задел под общую ленту «Входящие» в v2).
   - `local_path` (относительный POSIX-путь `uploads/{YYYY-MM}/{photo_uuid}/orig.jpg`), `thumb_path` (`.../thumb.jpg`, ~400 px), `ai_path` (`.../ai.jpg`, ~1600 px), `remote_url` (CDN-ссылка Ozon в MVP / постоянный S3 URL в v2). Хранение в папке `{photo_uuid}` исключает гонку имён при параллельной загрузке и делает перенос фото между карточками мгновенным `UPDATE` в БД.
   - `photo_role` (`raw_source` / `ozon_ready` / `ozon_remote`).
   - **Задел под v2:** `slot_type` (nullable), `sort_order` (int), `taken_at` (EXIF timestamp), `edit_recipe_json` (nullable JSON для недеструктивного редактора).
   - `sha256` (дедупликация и расчёт отпечатка пачки), `is_cover` (bool; автопереназначается при удалении/переносе обложки), `created_at`. Индекс: `(item_id, sort_order)`.

6. **`ozon_accounts`** — 4 кабинета Ozon (без секретов в БД!):
   - `id`, `code` (2 буквы, например `TS`), `name`, `color_hex`, `is_test` (bool), `client_id_env`, `api_key_env`, `vat_rate` (default `"0"` / «Не облагается»), `old_price_enabled` (bool), `old_price_markup_pct` (int, например `25`), `old_price_min_diff_rub` (int, default `20` — уточняется на Шаге 1).

7. **`ozon_listings`** — привязка товара к кабинету Ozon (в MVP создаётся сразу со статусом `draft` при создании карточки в активном кабинете):
   - `id`, `item_id` (FK), `account_id` (FK), `ozon_product_id` (nullable), `offer_id` (nullable до присвоения), `pending_offer_id` (для двухфазной смены артикула при восстановлении).
   - `ozon_status` (`draft` / `active` / `archived` / `processing` / `error`).
   - `last_pushed_template_url` (nullable — чтобы точно отличать отправленную заглушку от загруженных на сайте Ozon живых фото даже после смены `template_image_url` в настройках), `has_live_photos` (bool, default `False`).
   - `last_task_id`, `restore_stage` (`none` / `unarchived` / `offer_id_updated` / `attributes_submitted`), `last_error_json`, `synced_at`, `created_at`, `updated_at`.
   - Ограничения и индексы: `UNIQUE (item_id, account_id)`, `UNIQUE (account_id, offer_id)` + `CHECK (offer_id IS NULL OR length(offer_id) > 0)`, индекс `(account_id, ozon_product_id)`, индекс `(account_id, ozon_status)`.

8. **`sku_counters`**, **`sku_allocations`** и **`sku_history`**:
   - `sku_counters`: `(account_code, category_code)` PK, `last_number` (int), `pool_mode_enabled` (bool, default `True` на переходный период с Excel; в v3 выключается), `pool_start` (int, nullable), `pool_end` (int, nullable), `updated_at`.
   - `sku_allocations`: `id`, `account_id`, `category_code`, `offer_id` (unique per account), `number` (int), `item_id` (FK), `user_id` (FK), `allocation_reason` (`new` / `restore_rename`), `created_at` (indexed) — фиксирует каждый выданный номер (включая черновики/ошибки) для точной сводки смены.
   - `sku_history`: `id`, `item_id`, `account_id`, `old_offer_id` (indexed для поиска), `new_offer_id`, `changed_at`.

9. **`category_profiles`** и **`ozon_category_attributes`**:
   - `category_profiles`: `category_code` PK, `display_name`, `ozon_category_id`, `ozon_type_id`, `template_image_url`, `packaging_mm` (default 10), `packaging_g` (default 30), `size_presets_json`, `price_presets_json`, `price_min`, `price_max`, `price_must_end_with` (default `"4"`), `defect_chips_json`, `title_rules_json`, `annotation_template`, `bundle_prompt_template`, `constants_json`, `fallbacks_json`, `attribute_mapping_json` (связка полей ядра с `attribute_id` Ozon), `append_missing_attrs_to_annotation` (bool, default `False`), `max_photos_single` (default 8), `max_photos_bundle` (default 15).
   - `ozon_category_attributes` (кэш метаданных атрибутов категории Ozon для формы не-книг и русского маппера ошибок): `(ozon_category_id, ozon_type_id, attribute_id)` PK, `name`, `attr_type`, `is_required` (bool), `is_collection` (bool), `dictionary_id` (int), `updated_at`.

10. **Справочники Ozon (с привязкой к категории, общие для 4 кабинетов):**
    - `ozon_dictionary_cache`: `(ozon_category_id, ozon_type_id, attribute_id, dictionary_value_id)`, `value_text`, `normalized_text`, `used_in_shop` (bool — приоритет значений из своих карточек), `updated_at`.
    - `ozon_dictionary_misses` (отрицательный кэш): `(ozon_category_id, ozon_type_id, attribute_id, normalized_query)`, `checked_at` (TTL `OZON_NEGATIVE_CACHE_TTL_DAYS`, default 60 дней).
    - `aliases`: `(ozon_category_id, attribute_id, normalized_source_text)` → `dictionary_value_id`, `resolved_text`, `is_stale` (bool — самолечение при отказе Ozon).

11. **`background_jobs`** — персистентная очередь задач в БД:
    - `id`, `job_type` (`recognize_item` / `ozon_upload` / `ozon_restore` / `ozon_poll_task` / `ozon_catalog_sync`), `item_id`, `account_id`, `payload_json` (включает `photos_hash` для защиты от устаревших ответов ИИ), `status` (`queued` / `running` / `done` / `failed` / `cancelled`), `attempts`, `error_message`, `created_at`, `started_at`, `finished_at`.
    - Индексы: `(status, job_type, created_at)` + partial unique index `(item_id, job_type) WHERE status IN ('queued', 'running')` (защита от двойного клика на уровне БД).
    - Безопасный recovery при старте сервера: прерванные `recognize_item` и `ozon_poll_task` переводятся в `queued`, а прерванные `ozon_upload` / `ozon_restore` сначала сверяют статус с Ozon по `last_task_id` / `offer_id` / `ozon_product_id` (иначе переводятся в `failed` с кнопкой проверки/повтора, исключая слепую повторную отправку).

12. **`work_log`** и **`ai_usage_log`**:
    - `work_log`: `id`, `user_id`, `item_id`, `account_id`, `operation_type` (`create` / `restore_renamed` / `restore_kept_sku`), `offer_id`, `created_at` (сводка смены и тихий сбор истории под автоподсчёт выработки в v3).
    - `ai_usage_log`: `id`, `item_id`, `model`, `prompt_tokens`, `completion_tokens`, `estimated_cost_usd`, `status`, `created_at`. Индекс: `(created_at, status)`.

13. **Полнотекстовый поиск (`items_fts`):** виртуальная таблица SQLite FTS5, синхронизируемая с `items.search_text` (нормализованный текст с `ё→е`). Приоритет поиска: точное совпадение `item_isbns.isbn_clean` / `book_details.isbn_clean` / `offer_id` / `sku_history.old_offer_id` → FTS5 по словам в любом порядке → запасной проход `RapidFuzz` при опечатках.

---

## 4. Медиа-пайплайн и адаптер `MediaPublisher`

- **Пофайловая загрузка:** React отправляет выбранные фото по 1–2 файла по очереди с прогрессом и повтором при обрыве Wi-Fi; осиротевшие временные файлы в `DATA_DIR/tmp_uploads/` очищаются при старте сервера.
- **Нормализация (вне event loop, единый CPU-семафор `MEDIA_MAX_CONCURRENT_JOBS = 2`):**
  1. Атомарная запись во временный файл → регистрация `pillow_heif.register_heif_opener()` → декодирование по магическим байтам строго внутри `with Image.open(...)` (исключает `WinError 32` на Windows) → чтение EXIF `taken_at` → физический поворот по EXIF.
  2. Сохранение в `DATA_DIR/uploads/{YYYY-MM}/{photo_uuid}/`: `orig.jpg` (JPEG 92%), `thumb.jpg` (~400 px), `ai.jpg` (~1600 px); в БД пишется `rel_path.as_posix()`.
  3. Расчёт `sha256` (отсечение дублей в рамках карточки).
- **Перенос и удаление фото:** перемещение снимка в другую или новую карточку обновляет только `item_photos.item_id` без перезаписи файлов, автопереназначает `is_cover` и пересчитывает `photos_hash`.
- **Заменяемый адаптер `MediaPublisher`:**
  - Интерфейс: `get_public_image_urls(item, profile, mode) -> list[str]`.
  - **MVP (`TemplateUrlPublisher`):** возвращает `[profile.template_image_url]` для новых карточек и первичного вывода из архива (записывая отправленный URL в `ozon_listings.last_pushed_template_url`).
  - **v2 (`S3MediaPublisher`):** загружает обработанные файлы `ozon_ready` в российский S3 (Selectel / Timeweb / Yandex) через `boto3` и дописывает шаблонное предупреждение — без изменения остального кода.
- **Старые фото из Ozon:** не скачиваются на диск; хранятся только CDN-ссылки (`photo_role = "ozon_remote"`).

---

## 5. Конвейер распознавания, слияния и клонирования

Запускается в `background_jobs` (лимит параллельности: `AI_MAX_CONCURRENT_JOBS`) по кнопке «Распознать»:
1. **Локальный штрих-код (`zxing-cpp`, ~0.2 сек):** декодированный в память `PIL.Image` передаётся напрямую в `zxingcpp.read_barcodes(pil_img)` (без проблем с кириллическими путями на Windows); фильтрация строго по книжным префиксам `978`/`979` + валидация контрольной цифры + конвертация ISBN-10 ↔ ISBN-13. Все найденные разные ISBN сохраняются в `item_isbns` (один выбирается главным `is_primary=True` для атрибута Ozon, остальные доступны для внутреннего поиска без дописывания в аннотацию).
2. **Поиск по ISBN (таймаут 3–4 сек):** локальная БД (баннер «Найдено в архиве/базе») → Google Books / OpenLibrary.
3. **Vision + LLM (один комбинированный запрос через `AsyncOpenAI` + `httpx[socks]`):** сжатые фото `ai.jpg` (до 8 для одной книги / до 15 для комплекта) + справка из баз + правила `category_profiles` → строгий JSON (`Structured Outputs` + Pydantic): атрибуты, текстовый ISBN с титула, `annotation_plot` (или общая аннотация комплекта), предложенные дефекты, `warnings` по качеству фото.
   - Жёсткий запрет на заполнение `price` и на додумывание сюжета (`null` вместо догадок).
   - До 2 автоповторов (2 сек → 5 сек) при сетевых сбоях/429.
   - Детерминированный `photos_hash = sha256(sorted(photo.sha256))` по локальным фото карточки: при удалении/переносе/добавлении фото старые активные задачи `recognize_item` помечаются `cancelled`, устаревший ответ отбрасывается, а `workflow_status` откатывается корректно, не затирая новую активную задачу.
   - Контроль бюджета: проверка дневного лимита `AI_DAILY_REQUEST_LIMIT` (по `APP_TIMEZONE`) и предупреждение при повторном прогоне того же `photos_hash`.
   - Лёгкая кнопка **«Пересобрать аннотацию»** — текстовый запрос без повторной отправки фото.
4. **Слияние, сборка шаблонов (`services/templates.py`) и клонирование:**
   - Приоритет: `Человек (manual_locks)` → `Фото экземпляра` → `Базы (только пустые поля + подсказка конфликта в field_meta_json)`.
   - Снятие «замка» происходит автоматически при очистке поля; доступна кнопка «Вернуть вариант ИИ».
   - При перераспознавании: выбор «Заменить данные ИИ/баз, сохранить ручной ввод» (по умолчанию) или «Перезаписать всё текстом с нуля» (цену, вес и габариты ИИ не трогает никогда).
   - Пометка `(дефект)` в названии (с живым счётчиком символов) и шаблонная часть аннотации собираются единым бэкенд-сервисом `templates.py` из `category_profiles`.
   - Клонирование партии (`POST /api/items/{id}/clone` для split-кнопки `Создать похожую | ▾`): принимает список выбранных полей `copy_fields` (включая опциональную цену/дефекты/название; фото, ISBN экземпляра и `offer_id` исключены всегда).

---

## 6. Справочники Ozon, артикулы, выгрузка и восстановление

### 6.1. Подбор `dictionary_value_id` (для каждого соавтора/значения отдельно)
1. `aliases` (личные синонимы; при отказе Ozon помечаются `is_stale=True`).
2. `ozon_dictionary_cache` — сначала строки с `used_in_shop=True` (автонаполняются при импорте и синхронизации каталога Ozon), затем остальные закэшированные словари. Нормализация (`ё→е`, перестановка «Фамилия Имя», транслит) + `RapidFuzz`: `≥ 95%` → зелёное, `75–94%` → жёлтое со списком кандидатов. **Защита от однофамильцев:** для людей (авторы, переводчики, иллюстраторы) при разных инициалах никогда не ставится зелёный автоматически.
3. Точечный поиск через Ozon API (для гигантских словарей) с сохранением найденного ID в `ozon_dictionary_cache`.
4. `ozon_dictionary_misses` (отрицательный кэш, TTL `OZON_NEGATIVE_CACHE_TTL_DAYS`): если значения нет — запоминается дата `checked_at`; снимается сразу при синхронизации каталога, ручном выборе или по кнопке «Проверить снова».
5. Результат резолвинга и выбранный пользователем `dictionary_value_id` сохраняются в `items.field_meta_json`. При отсутствии: для обязательного поля — `fallback_dictionary_id` (жёлтое) или красная ошибка; для необязательного — пропуск (плюс опциональный переключатель дописывания в аннотацию без дубля текста).

### 6.2. Пулы артикулов, выгрузка, `task_id` и защита живых фото
- **Пул артикулов на переходный период с Excel (`services/sku.py`):** при вводе брони диапазона (`pool_start..pool_end`) весь блок номеров одним пакетным запросом проверяется на свободность в Ozon (включая архив) и локально (`ozon_listings.offer_id`, `pending_offer_id`, `sku_allocations`, `sku_history`). Неизрасходованный остаток пула переносится на следующую смену, при исчерпании пула автовыдача блокируется до новой брони, а копируемая сводка смены показывает выданный диапазон, остаток пула и отдельной строкой — восстановления со старым артикулом.
- **Светофор валидации (Pydantic):** красные ошибки блокируют отправку; жёлтые предупреждения не блокируют одиночную выгрузку, но в массовой выгрузке «Выбрать все готовые» действует **строгий режим** — попадают только полностью зелёные или лично подтверждённые (`review_confirmed=True`) карточки.
- **Пакетная выгрузка и опрос `task_id`:** отправка через `background_jobs` по одной карточке с паузами (защита от HTTP 429). Опрос `task_id`: `3 → 10 → 30 сек`, далее `ozon_processing` раз в 2 минуты (до 15 мин) + ручная кнопка «Проверить статус».
- **Переход `ozon_needs_photos → ready` и защита живых фото:** карточка переходит в `ready` автоматически при синхронизации каталога (когда вместо `last_pushed_template_url` на Ozon появились реальные CDN-фото) либо по кнопке «Проверить фото» в карточке/списке. Перед обновлением **любой карточки с `ozon_product_id IS NOT NULL`** (кроме шага восстановления из архива) выполняется точечный запрос её актуальных фото с Ozon — отправка шаблона поверх живых фото заблокирована.
- **Расшифровка ошибок:** сопоставление кодов ошибок Ozon с `ozon_category_attributes` / `attribute_mapping_json` и подсветка проблемного поля на русском + спойлер «Техдетали» (сырой JSON).

### 6.3. Пошаговое «Восстановление» с идемпотентными чекпоинтами
1. При открытии архивной карточки переменные поля (цена, дефекты, название, аннотация) принудительно помечаются жёлтым в `field_meta_json`; `dimensions_include_packaging=True`.
2. Пересчёт `old_price` по формуле `ozon_accounts` от новой цены (с учётом `old_price_min_diff_rub` и порогов Ozon из Шага 1).
3. Пошаговое выполнение с предварительной сверкой состояния товара на Ozon по неизменному `ozon_product_id` (при повторе после сбоя сети/питания):
   - `unarchived`: вывод из архива (`product/unarchive`).
   - `offer_id_updated`: смена старого артикула через `product/update/offer-id` (только если не соответствует стандарту), запись в `sku_allocations` и `sku_history`. Если на Ozon `offer_id` уже равен `pending_offer_id`, чекпоинт продвигается идемпотентно без повторного запроса.
   - `attributes_submitted`: отправка обновлённых атрибутов, цены, `old_price` и замена старых фото прошлого экземпляра на `[template_image_url]` → получение `last_task_id`.
   - Финал восстановления (`restore_stage = 'none'`, статус `ozon_needs_photos`, запись в `work_log`) фиксируется **только после успешного завершения `task_id`** на стороне Ozon.
4. Если Ozon API возвращает невосстановимый отказ на смену старого `offer_id` или древней категории — показывается запасная кнопка **«Создать новую карточку на основе архивной с новым артикулом»**.

---

## 7. Надёжность и бэкапы
- При первом запуске сервера за день (если последнему бэкапу > 24 часов) выполняется безопасный горячий бэкап SQLite через `VACUUM INTO` в `DATA_DIR/backups/app_YYYY-MM-DD.db` (с предварительным удалением незавершённого временного файла и нормализацией POSIX-пути на Windows; хранятся последние `BACKUP_KEEP_COUNT` копий + кнопка «Скачать бэкап» в настройках).
- Сырые фото `DATA_DIR/uploads/` в MVP хранятся только локально; перенос готовых фото в постоянный S3 запланирован на v2.
- Автосохранение на фронтенде: попольный `PATCH` с debounce, однополосная очередь отправки (без гонок запросов) + временный буфер в `localStorage` при обрыве Wi-Fi.
