# ARCHITECTURE.md — Техническая архитектура (MVP → v2/v3)

> **Статус:** v1.1 — актуализировано по итогам разведки 4-го тестового кабинета Ozon Seller API (`scripts/probe_ozon/`, `docs/ozon-samples/`, 2026-12-06) и 8 согласованных с владельцем решений. Реальные ID категорий/атрибутов, ограничения словарей, формат `vat`, пороги `old_price`, поведение `images`, `unarchive`, `update/offer-id` и `/v1/product/import/prices` зафиксированы в разделе 6 и `docs/DECISIONS.md` (`ADR-013`–`ADR-017`).


**Состояние разработки.** Фазы 0–5 завершены: доступны вход по PIN, управление сотрудниками, настройки кабинетов и категорий, просмотр локальной схемы Ozon, бронь пулов и сводка Excel, медиа-пайплайн с нормализацией JPEG/HEIF, базовый API карточек/фото/шаблонов, мобильный экран приёмки «+ Новый товар», двухпроходной импорт и быстрое обновление каталога Ozon, точечная проверка фото и единый поиск по каталогу. Серверный конвейер распознавания реализован и ожидает приёмки на книге. Рабочее место проверки, резолвер справочников и выгрузка относятся к фазам 7–8.

---

## 1. Высокоуровневая схема и режим запуска

- **Монолитный локальный сервис на одном порту (`0.0.0.0:8000`):**
  - Backend: **Python 3.12 + FastAPI** (управление пакетами через `uv` + `uv.lock`).
  - Frontend: **React + TypeScript + Tailwind CSS (Vite)**. В dev-режиме — Vite dev server с proxy на `:8000`; в рабочем режиме (`prod/pilot`) — собранная статика `frontend/dist/` раздаётся самим FastAPI со строгим SPA fallback (`index.html`):
    - префиксы `/api/*` и `/media/*` никогда не попадают в SPA fallback (возвращают честный HTTP `404`);
    - `index.html` всегда отдаётся с `Cache-Control: no-cache, no-store, must-revalidate` (исключает залипание старых бандлов в iOS Safari), а `/assets/*` — с `immutable`;
    - путь к файлу проверяется через `resolved.is_relative_to(dist_dir)` против path traversal.
  - **Доставка на офисный Windows-ПК без Node.js (шаг 8.2):** скрипт `scripts/build_release.py` на Mac собирает релизный бандл (с готовым `frontend/dist`), который разворачивается/обновляется на Windows в 1 клик.
  - Типобезопасность: TypeScript-типы API генерируются из `app.openapi()` FastAPI через `openapi-typescript` (`npm run generate:api`, без необходимости поднимать сервер).
- **Запуск в один клик и защита от ОС-ловушек (шаг 8.2):**
  - macOS: `start.command` (запускает сервер под `caffeinate -i`, чтобы MacBook не засыпал в ходе смены).
  - Windows: `start.bat` (`chcp 65001` + `PYTHONUTF8=1`, разовая настройка правила брандмауэра для порта `8000` и проверка наличия Microsoft VC++ Redistributable x64 под `zxing-cpp`); при старте процесса Python через `ctypes` запрещает уход ПК в сон (`SetThreadExecutionState`) и отключает `QuickEdit Mode` консоли (чтобы случайный клик мышкой по окну не замораживал Uvicorn).
  - При старте сервер определяет все локальные LAN IPv4 (`192.168.*` / `10.*`), игнорируя виртуальные адаптеры VPN, и выводит в консоль и на экран ПК **QR-код** (`http://<local-ip>:8000`) с переключателем IP при наличии нескольких сетей.
- **Доступ и контекст смены:**
  - Лёгкая аутентификация: ввод `APP_PIN` (из `.env`) + выбор имени сотрудника из `users` → HMAC-подписанная (`APP_SECRET_KEY`, с автогенерацией в `DATA_DIR/.secret_key`, если пусто) HttpOnly cookie на 30 дней.
  - `GET /api/auth/employees` без сессии отдаёт только `id` и `name` активных сотрудников. `POST /api/auth/login` принимает `{pin, user_id}`, возвращает `{id, name, role, is_active}` и устанавливает cookie `bookinistic_session` с `SameSite=Strict` и `Secure` на HTTPS. Пустой `APP_PIN` отключает вход. `GET /api/auth/me` возвращает профиль по cookie, `POST /api/auth/logout` очищает cookie браузера.
  - Защищённые роуты используют `require_user` / `CurrentUser` из `backend.api.auth`. При каждом запросе проверяются подпись, срок действия и активность профиля. `/api/jobs` и `/api/backups` требуют сессию, `/api/health` остаётся открытым. Роль выбирается вместе с профилем при входе по общему PIN.
  - Управление сотрудниками доступно из профиля с ролью `admin`: `GET /api/users` показывает все профили, `POST /api/users` принимает `{name}` и создаёт сотрудника с ролью `manager`, `DELETE /api/users/{user_id}` деактивирует профиль с немедленным отзывом доступа по его cookie. Собственный профиль деактивировать нельзя.
  - Глобальный переключатель активного кабинета Ozon с **цветной шапкой** (`ozon_accounts.color_hex`). В MVP действует правило **«1 экземпляр = 1 кабинет со старта»**: черновик сразу получает запись в `ozon_listings` (`ozon_status='draft'`) для выбранного кабинета (с правом переноса в другой кабинет до первой выгрузки), а рабочие списки изолированы по активному магазину.
  - После входа React открывает «Настройки» с переходом на мобильный экран приёмки «+ Новый товар». Выбранный `account_id` хранится в браузере в разрезе `users.id`. При перезагрузке той же вкладки браузера восстанавливаются открытый экран («Настройки» или «+ Новый товар»), раздел настроек и выбранная категория, а черновик буферизуется в `localStorage` по сотруднику, кабинету и идентификатору вкладки. Буфер хранит `id`, базовую версию, неотправленные поля, последний подтверждённый снимок полей формы и UUID незавершённого создания. После F5 очередь возобновляется с существующим ID или с прежним UUID создания. Мобильный экран предлагает открыть локальные черновики из других вкладок и подхватывает прежний общий буфер. При удалении или переносе из доступных локальных полей можно создать новый черновик. Сами снимки остаются в исходной карточке и при таком копировании не переносятся. При отсутствии сохранённого кабинета шапка выбирает первый доступный. API пула и карточек получают ID выбранного кабинета явно. Такой же контекст предусмотрен для будущих рабочих экранов.
  - **API карточек и фото** защищено `require_user` и `require_same_origin`. `POST /api/items` принимает `{account_id, category_code?, draft_id?}` и сохраняет карточку и один листинг `draft` в одной транзакции. Переданный UUID v4 используется как `items.id`. Повтор от того же сотрудника в том же кабинете возвращает текущую карточку с `201`, её категория и поля при повторе не сбрасываются. Удалённая карточка не восстанавливается по этому запросу. `GET /api/items?account_id=…` выдаёт список кабинета с `limit` и `offset`. Флаг `draft_only=true` выбирает листинги `draft` без `ozon_product_id`. `GET /api/items/{id}` включает фото, текущий `photos_hash`, версию, атрибуты и листинги. `DELETE /api/items/{id}` отправляет карточку в корзину.
  - `PATCH /api/items/{id}` принимает `{base_version, dirty_fields, unlock_fields?, client_id?}` и возвращает актуальную карточку с `applied_fields` и `merged_over_newer_version`. `POST /api/items/{id}/transfer` с `{target_account_id}` переносит черновик до первой выгрузки и отменяет распознавание для прежнего кабинета. `POST /api/items/{id}/recognize` возвращает `202` с задачей `recognize_item`. При повторе того же режима для тех же фото и кабинета возвращается текущая активная задача. Запрос другого режима при активной задаче возвращает `409`. Мобильный клиент передаёт `expected_account_id` при `PATCH`, загрузке и мутациях фото и при постановке распознавания. Кабинет сверяется под блокировкой записи, несовпадение возвращает `409` с `detail.reason=account_changed`. Для распознавания достаточно локального фото или введённого через PATCH ISBN. Параметр запроса `mode` принимает `keep_manual` (по умолчанию), `reset_texts` и `annotation`. Последний режим использует текст заполненной карточки. Поле ISBN и кнопки режимов на ПК появятся в 7.2. `created_by` и `triggered_by_user_id` берутся из текущей сессии.
  - **API настроек** (`/api/settings`) использует `require_user` и `require_same_origin`. Все вошедшие сотрудники могут читать настройки и резервировать номера для смены. Создание кабинета и правка кабинетов или профилей категорий доступны администратору.
    - `GET /accounts`, `POST /accounts`, `PUT /accounts/{account_id}` — список, добавление и сохранение кабинета. При создании `credential_slot` принимает `test`, `main`, `owner1` или `owner2` и определяет пару имён `OZON_*_CLIENT_ID` / `OZON_*_API_KEY` из `.env.example`. API возвращает идентификатор комплекта, БД хранит имена переменных. Код магазина и комплект реквизитов фиксируются при создании.
    - `GET /categories`, `PUT /categories/{category_code}` — список и сохранение общих профилей с неизменным `category_code`. `GET /attributes/{ozon_category_id}/{ozon_type_id}` отдаёт локальную схему Ozon для выбранной пары. Требования магазина редактируются по ключу поля или ID атрибута через `field_rules_json`, где у правила есть `requirement`, `autofill` (`auto` / `manual`) и `hide_constant`. API профилей и серверный валидатор поддерживают прежний ключ `level`. При сохранении правила приводятся к `requirement`. Применение `autofill` и `hide_constant` относится к будущим экранам карточки и распознавания. Для проверки карточки числовой ключ относится к `extra_attributes_json.<ID>`. Переопределения `field_rules_json` в кабинете заменяют правила отдельных полей, остальные правила сохраняются. Из `profile_overrides_json[category_code]` уже применяются префикс артикула, проверки цены и требования отдельных полей. Остальные переопределения сохраняются для следующих шагов.
    - `epoch_rules_json` содержит `ranges` с включительными границами `min_year` / `max_year` и `default` для неизвестного года. Цель каждого правила описана парой `ozon_category_id` / `ozon_type_id`. В `subtype_profiles_json` такая пара хранится по коду подтипа вместе с его `constants_json`.
    - `GET/POST /accounts/{account_id}/pools/{category_code}` читает пул или резервирует `{count, start_number?}`. Пропуск `start_number` продлевает пул. Начало пула допускает номера свыше 99999, активный проверяемый диапазон содержит до 99999 номеров. Вся бронь сверяется с локальной БД и `/v3/product/info/list` (включая архив) через `services/ozon_sku_check.py`. При недоступной проверке ответ содержит ошибку, а бронь сохраняется только после успешной сверки. Пока в пуле остались номера, смена его эффективного префикса возвращает `409`. Интерфейс поддерживает бронь и продление. Остаток расходуется при присвоении артикула и переносится между сменами.
    - `GET /accounts/{account_id}/shift-summary?shift_date=YYYY-MM-DD` отдаёт `{shift_date, text}` для Excel, дата по умолчанию определяется через `APP_TIMEZONE`. Выбранная дата фильтрует операции смены, а остаток пула показывается на момент формирования сводки.
    - Миграция `0004_seed_ozon_settings` заполняет отсутствующие настройки `TS`, профили `BK/MG/VN/CS/CD` и снимок подтверждённых атрибутов шага 1.2. Схему антикварных журналов загружает первичный импорт каталога (§6.3).

---

## 2. Структура репозитория

Пути с пометкой «план» относятся к последующим шагам.

```text
bookinistic-studio/
├── AGENTS.md
├── pyproject.toml
├── uv.lock
├── alembic.ini                  # Конфигурация миграций Alembic (backend/db/migrations)
├── .env.example
├── .gitignore
├── start.command                # План 8.2: запуск на macOS
├── start.bat                    # План 8.2: запуск на Windows
├── scripts/
│   ├── export_openapi.py        # Выгрузка OpenAPI JSON из app.openapi() для генерации TS-типов
│   ├── probe_ozon/              # Шаг 1: разведка 4-го тестового кабинета Ozon (client, helpers, block_catalog, block_lifecycle, block_media_pricing, cli + фасад __init__.py и __main__.py)
│   ├── import_ozon_test.py       # Очередь импорта тестового кабинета и проверка права на штрихкоды
│   ├── ui_verify_server.py     # Изолированный стенд браузерной приёмки
│   └── build_release.py         # План 8.2: релизный бандл с готовым frontend/dist
├── backend/
│   ├── main.py                  # Точка входа FastAPI, SPA static, lifespan (ключ сессии, recovery + backup)
│   ├── config.py                # Pydantic Settings из .env (APP_*, DATABASE_URL, DATA_DIR, OZON_*, AI_*, лимиты)
│   ├── book_year.py             # Общий диапазон года издания для импорта и API карточек
│   ├── db/
│   │   ├── session.py           # Async engine, SQLite PRAGMA hooks, диалектные хелперы, session factory
│   │   ├── models/              # SQLAlchemy 2.0 ORM-модели по 4 контурам (base, core, ozon, catalog, ops + фасад __init__.py)
│   │   ├── search/              # SearchRepository: SQLite FTS5 → будущий PostgreSQL tsvector (text, fuzzy, repository + фасад __init__.py)
│   │   └── migrations/          # Alembic migrations
│   ├── heavy_cpu.py             # Общий лимит для декодирования фото и RapidFuzz
│   ├── api/                     # Роутеры auth (включая users), settings, jobs, backups, items, catalog, photos
│   ├── services/
│   │   ├── auth.py              # HMAC-подпись сессии и хранение локального ключа
│   │   ├── item_patch/          # Попольный PATCH, слияние с фоновыми воркерами, manual_locks, мягкое удаление (types, errors, storage, validation, lifecycle, merge + фасад __init__.py)
│   │   ├── media.py             # HEIC, EXIF, превью, SHA-256 и MediaPublisher
│   │   ├── sku/                 # Генерация артикулов, пулы Excel, проверка в Ozon, сводка смены (types, errors, formatting, occupancy, pool, allocation, rename, summary + фасад __init__.py)
│   │   ├── templates.py         # Сборка заголовка и annotation_final
│   │   ├── recognition.py       # Конвейер распознавания
│   │   ├── ai_adapter.py        # OpenAI-совместимый адаптер, строгий ответ и квота
│   │   ├── dictionaries.py      # План 7.1: гибридные справочники Ozon
│   │   ├── ozon_sku_check.py    # Проверка диапазонов артикулов в Ozon
│   │   ├── ozon_client.py       # Общий клиент чтения Ozon Seller API для импорта и проверки артикулов
│   │   ├── ozon_sync/           # Первичный импорт, быстрое обновление (job ozon_catalog_sync) и точечная проверка фото
│   │   │   ├── __init__.py      # Фасад импорта и функций наблюдения фото
│   │   │   ├── importer.py      # Оркестрация, два прохода каталога и пакеты карточек
│   │   │   ├── batches.py       # Сохранение пакетов, снимков и ссылок фото
│   │   │   ├── cards.py         # Профили, преобразование полей Ozon в карточку
│   │   │   ├── photos.py        # Чистый разбор и классификация наблюдений фото
│   │   │   ├── photo_check.py   # Точечная проверка фото одной карточки по product_id
│   │   │   ├── dictionaries.py  # Загрузка схем и наполнение кэша при импорте
│   │   │   ├── runtime.py       # Проверка отмены задачи
│   │   │   └── types.py         # Типы и общие преобразования значений
│   │   ├── upload_restore.py    # План 8.1: выгрузка, восстановление и защита фото
│   │   ├── worker/              # Постоянная фоновая очередь на таблице background_jobs (errors, types, queue, recovery, runner + фасад __init__.py)
│   │   └── backup.py            # Ежедневный горячий бэкап SQLite (VACUUM INTO)
│   └── tests/                   # pytest: conftest.py, factories.py, доменные тесты (test_db_session, test_item_patch_merge, test_search_fts, test_backup, test_worker, sku/) и фикстуры из docs/ozon-samples/
├── frontend/                    # React + TypeScript + Tailwind (Vite + openapi-typescript)
├── data/                        # DATA_DIR (в .gitignore): app.db, .secret_key, uploads/, backups/
└── docs/
    ├── SPEC.md
    ├── ARCHITECTURE.md
    ├── PLAN.md
    ├── DECISIONS.md
    ├── WORKFLOW.md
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
- **Попольное обновление карточки.** HTTP-роут `PATCH /api/items/{id}` передаёт в серверный сервис только изменённые пользователем поля (`dirty_fields`) и `base_version`. Фоновый воркер (`recognize_item` / `ozon_poll_task`) в финальной короткой транзакции перечитывает актуальный `manual_locks_json` и пишет только в незалоченные поля. Если `version` вырос из-за фоновой задачи, `PATCH` применяет поля пользователя поверх свежей версии, записывает их в `manual_locks_json` и возвращает новый `version` без `409`. Сервис сигнализирует о конфликте при несовместимых правках одного поля, неверной базовой версии или активной операции выгрузки либо восстановления. Любая правка, порождающая жёлтое предупреждение, сбрасывает `review_confirmed = False`.
- Переносимость: стандартные типы SQLAlchemy (UUID как строка 36 символов, все внешние 64-битные числовые ID Ozon — `BigInteger` против переполнения `INT4` в PostgreSQL, даты UTC + расчёт смен/лимитов по `APP_TIMEZONE`, JSON), пути файлов строго `rel_path.as_posix()`. Поиск изолирован в `SearchRepository`. Текущая БД — SQLite. Для развёртывания на PostgreSQL потребуется драйвер `asyncpg` и интеграционный прогон на PostgreSQL. В текущем наборе тестов проверяется компиляция PostgreSQL DDL.

### 3.2. Схема таблиц (нейтральное ядро + модули Ozon/ИИ)

#### Карта 4 смысловых контуров БД (19 таблиц SQLAlchemy + виртуальный FTS5)

| Контур                                                               | Таблицы                                                                                                       | Назначение простыми словами                                                                                                                                                                 |
| -------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **1. Физическое ядро и медиа** _(не зависит от Ozon)_                | `users`, `items`, `book_details`, `item_isbns`, `item_raw_snapshots`, `item_photos`                           | Конкретный физический экземпляр на руках (цена, замеры, дефекты, авторы, все ISBN комплекта, локальные/удалённые фото и изолированные тяжёлые JSON-слепки).                                 |
| **2. Витрина, кабинеты и артикулы Ozon**                             | `ozon_accounts`, `ozon_listings`, `sku_counters`, `sku_allocations`, `sku_history`                            | Настройки 4 магазинов (без ключей в БД), карточка товара в конкретном кабинете (чекпоинты восстановления и защита живых фото), счётчики, пулы Excel и невозвратный журнал выданных номеров. |
| **3. Профили категорий и гибридные словари** _(общие на 4 кабинета)_ | `category_profiles`, `ozon_category_attributes`, `ozon_dictionary_cache`, `ozon_dictionary_misses`, `aliases` | Правила 5 категорий (`BK`/`MG`/`VN`/`CS`/`CD`, эпохи, подтипы, шаблоны), схема атрибутов Ozon, локальный кэш значений `dictionary_value_id`, отрицательный кэш (60 дней) и личные синонимы. |
| **4. Фоновая очередь и операционные логи**                           | `background_jobs`, `work_log`, `ai_usage_log` _(+ виртуальный `items_fts`)_                                   | Персистентная очередь задач ИИ/Ozon с защитой от двойного клика, журнал выработки смены и учёт токенов/лимита ИИ.                                                                           |

```mermaid
erDiagram
    users ||--o{ items : "created_by"
    users ||--o{ sku_allocations : "user_id"
    users ||--o{ background_jobs : "triggered_by_user_id"
    users ||--o{ work_log : "user_id"

    items ||--o| book_details : "1:1 item_id"
    items ||--o{ item_isbns : "1:N item_id"
    items ||--o| item_raw_snapshots : "1:1 item_id"
    items ||--o{ item_photos : "1:N nullable item_id"
    items ||--o{ ozon_listings : "1:N item_id"
    items ||--o{ sku_allocations : "item_id"
    items ||--o{ sku_history : "item_id"
    items ||--o{ background_jobs : "item_id"
    items ||--o{ work_log : "item_id"
    items ||--o{ ai_usage_log : "item_id"

    ozon_accounts ||--o{ ozon_listings : "account_id"
    ozon_accounts ||--o{ sku_counters : "PK account_id"
    ozon_accounts ||--o{ sku_allocations : "account_id"
    ozon_accounts ||--o{ sku_history : "account_id"
    ozon_accounts ||--o{ background_jobs : "account_id"
    ozon_accounts ||--o{ work_log : "account_id"

    category_profiles ||--o{ sku_counters : "PK category_code"
    category_profiles ||--o{ sku_allocations : "category_code"

    ozon_category_attributes {
        bigint ozon_category_id PK
        bigint ozon_type_id PK
        bigint attribute_id PK
    }
    ozon_dictionary_cache {
        bigint ozon_category_id PK
        bigint ozon_type_id PK
        bigint attribute_id PK
        bigint dictionary_value_id PK
    }
    ozon_dictionary_misses {
        bigint ozon_category_id PK
        bigint ozon_type_id PK
        bigint attribute_id PK
        string normalized_query PK
    }
    aliases {
        bigint ozon_category_id PK
        bigint ozon_type_id PK
        bigint attribute_id PK
        string normalized_source_text PK
    }
```

1. **`users`** — лёгкий список сотрудников для фиксации авторства:
   - `id`, `name`, `role` (`manager` / `owner` / `admin`), `is_active`, `created_at`.
   - Миграция `0003_seed_initial_admin` создаёт профиль «Администратор», если активного администратора ещё нет. Профили, на которые могут ссылаться записи об авторстве, сохраняются при откате этой миграции.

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
   - `book_details`: `authors_json`, `publisher`, `year` (int), `isbn_clean` (indexed, non-unique, главный выбранный ISBN для Ozon), `isbn_formatted`, `pages` (int), `pages_breakdown_json` (nullable JSON со слагаемыми страниц по томам для встроенного сумматора комплектов), `print_run` (int), `binding`, `series`, `translators_json`, `illustrators_json`, `language`, `genre`, `age_restriction`. _(Тираж `print_run` и комплектация/количество томов не имеют отдельных атрибутов Ozon ни в одной из 3 эпох `BK` — хранятся локально и при необходимости выводятся в текст `4191` «Аннотация» через `templates.py`.)_
   - `item_isbns`: `id`, `item_id` (FK `items`), `isbn_clean` (indexed — позволяет найти комплект по любому распознанному тому), `isbn_formatted`, `is_primary` (bool), `source` (`barcode` / `ocr` / `manual`). В атрибут Ozon (`4184`) уходит `is_primary`, в текст аннотации лишние ISBN не дописываются.
   - _(В будущем миграциями добавляются `vinyl_details`, `magazine_details`, `media_details`; в MVP редкие/категорийные поля не-книг и комплексные группы вроде `CD_film` `9321`/`9308` покрываются `extra_attributes_json`.)_

4. **`item_raw_snapshots`** (1-к-1 с `items`, изолированные тяжёлые JSON-слепки, чтобы `items` оставалась быстрой):
   - `item_id` (PK/FK), `raw_ozon_payload` (JSON), `ai_raw_json` (JSON), `isbn_raw_json` (JSON), `ai_warnings_json` (JSON), `last_ai_photos_hash` (SHA-256 набора фото последнего прогона ИИ), `updated_at`.

5. **`item_photos`** — локальные и удалённые фото:
   - `id` (UUID PK), `item_id` (FK `items`, **nullable** — задел под общую ленту «Входящие» в v2).
   - `local_path` (относительный POSIX-путь `uploads/{YYYY-MM}/{photo_uuid}/orig.jpg`), `thumb_path` (`.../thumb.jpg`, ~400 px), `ai_path` (`.../ai.jpg`, ~1600 px), `remote_url` (CDN-ссылка Ozon в MVP / постоянный S3 URL в v2). Хранение в папке `{photo_uuid}` исключает гонку имён при параллельной загрузке и делает перенос фото между карточками мгновенным `UPDATE` в БД.
   - `barcode_isbns_json` (nullable JSON) хранит считанные с этого фото коды. Перенос и удаление кадра пересчитывают строки источника `barcode` и поисковый текст обеих затронутых карточек. Ручной выбор ISBN сохраняется.
   - `photo_role` (`raw_source` / `ozon_ready` / `ozon_remote`).
   - **Задел под v2:** `slot_type` (nullable), `sort_order` (int), `taken_at` (EXIF timestamp), `edit_recipe_json` (nullable JSON для недеструктивного редактора).
   - `sha256` (дедупликация и расчёт отпечатка пачки), `is_cover` (bool; автопереназначается при удалении/переносе обложки), `created_at`. Индекс: `(item_id, sort_order)`.

6. **`ozon_accounts`** — 4 кабинета Ozon (без секретов в БД!):
   - `id`, `code` (буквы, например `TS` или `SHOP`, код фиксируется при создании), `name`, `color_hex`, `is_test` (bool), `client_id_env`, `api_key_env`, `vat_rate` (строка в `[0..1]`, default `"0"` — «Не облагается»; Ozon возвращает `"0.00"`), `auto_action_enabled` (строка, default `"DISABLED"` — явное отключение автоакций при обновлении цен), `auto_generate_barcode` (bool, default `False` — опциональный вызов `POST /v1/barcode/generate` после получения `ozon_product_id` при наличии прав ключа), `old_price_enabled` (bool), `old_price_markup_pct` (int, default `25`), `old_price_low_threshold_rub` (int, default `400`), `old_price_min_diff_rub` (int, default `21` — для `price ≤ 400 ₽`, т.к. Ozon требует строго `> 20 ₽`), `old_price_min_discount_pct` (numeric/float, default `5.0` — строго `> 5%` от `old_price` при `400 < price ≤ 10000 ₽`), `old_price_high_threshold_rub` (int, default `10000`), `old_price_high_min_diff_rub` (int, default `501` — для `price > 10000 ₽`, строго `> 500 ₽`), `profile_overrides_json` (nullable JSON — опциональные переопределения `sku_code`, `template_image_url`, шаблона аннотации и т.д. для конкретного кабинета поверх общих `category_profiles`).

7. **`ozon_listings`** — привязка товара к кабинету Ozon (в MVP создаётся сразу со статусом `draft` при создании карточки в активном кабинете):
   - `id`, `item_id` (FK), `account_id` (FK), `ozon_product_id` (nullable), `offer_id` (nullable до присвоения), `pending_offer_id` (для двухфазной смены артикула при восстановлении).
   - `ozon_category_id` (int, nullable), `ozon_type_id` (int, nullable) — фактическая пара `(description_category_id, type_id)` карточки (для автоподбора/ручного переключения эпох `BK`/`MG`, выбора подтипа `CD_film`/`CS_blank` и сохранения категории при импорте).
   - `ozon_barcodes_json` (nullable JSON — список складских штрихкодов Ozon `barcodes` при импорте/генерации; в v3 совместимо с единой уникальной наклейкой общего склада).
   - `ozon_status` (`draft` / `active` / `archived` / `processing` / `error`).
   - `last_pushed_template_url` (nullable, отправленный исходный URL шаблона), `last_pushed_template_cdn_url` (nullable, CDN-копия внешнего шаблона), `has_live_photos` (bool, default `False`, порог готовности по последнему полному ответу Ozon описан в §6.4).
   - `last_task_id`, `restore_stage` (`none` / `unarchived` / `attributes_submitted` / `offer_id_updated`), `last_error_json`, `synced_at`, `created_at`, `updated_at`.
   - Ограничения и индексы: `UNIQUE (item_id, account_id)`, `UNIQUE (account_id, offer_id)` + `CHECK (offer_id IS NULL OR length(offer_id) > 0)`, индекс `(account_id, ozon_product_id)`, индекс `(account_id, ozon_status)`.

8. **`sku_counters`**, **`sku_allocations`** и **`sku_history`**:
   - Формат артикула: два непустых буквенных кода без разделителя и положительный счётчик с дополнением нулями до пяти цифр. После `99999` номер растёт автоматически. Совместное ограничение кодов — 40 букв, чтобы полный артикул помещался в 50 символов до верхней границы переносимого `INTEGER` (`2147483647`). Каждому из кодов требуется минимум одна буква, значит максимальная длина отдельного кода составляет 39 букв. Миграция `0005_expand_sku_codes` сохраняет старые артикулы, пулы и ссылки.
   - `sku_counters`: `(account_id, category_code)` PK (FK `ozon_accounts.id`, `category_profiles.category_code`), `last_number` (int), `pool_mode_enabled` (bool, default `True` на переходный период с Excel; в v3 выключается), `pool_start` (int, nullable), `pool_end` (int, nullable), `updated_at`. Счётчик единый на `BK` (все 3 эпохи книг) и единый на `MG` (все эпохи журналов). При генерации артикула префикс категории берётся из `ozon_accounts.profile_overrides_json` (если переопределён для кабинета) с фолбэком на `category_profiles.sku_code`.
   - `sku_allocations`: `id`, `account_id`, `category_code`, `offer_id` (unique per account), `number` (int), `item_id` (FK), `user_id` (FK), `allocation_reason` (`new` / `restore_rename`), `created_at` (indexed) — фиксирует каждый выданный номер (включая черновики/ошибки) для точной сводки смены.
   - `sku_history`: `id`, `item_id`, `account_id`, `old_offer_id` (indexed для поиска), `new_offer_id`, `changed_at`.
   - **Реализация (`services/sku/`, Шаг 2.3, см. ADR-018/019):** `allocate_next_sku` / `assign_sku_to_listing` (идемпотентно) / `reserve_sku_pool` / `set_pool_mode` / `check_sku_availability` (4 локальные таблицы + `RemoteSkuChecker` вне транзакции) / `transfer_draft_to_account` (старый номер сгорает, не возвращается в счётчик) / двухфазное переименование `prepare_pending_sku_rename` → `commit_pending_sku_rename` (+ `abort_pending_sku_rename`) / `build_shift_sku_summary` (копируемая «Сводка смены» для Excel). В SQLite регистрируются Unicode-`upper`/`lower`.

9. **`category_profiles`** и **`ozon_category_attributes`**:
   - `category_profiles`: `category_code` PK (неизменный внутренний ключ `BK`/`MG`/`VN`/`CS`/`CD`), `sku_code` (редактируемый буквенный префикс артикула, например `CS` → `CASSETTE`), `display_name`, `ozon_category_id` (дефолтная категория), `ozon_type_id` (дефолтный тип), `epoch_rules_json` (правила автоподбора `description_category_id` по году для `BK`/`MG` + дефолт при пустом годе), `subtype_profiles_json` (альтернативные пары `(ozon_category_id, ozon_type_id)` и их константы без правки кода, например `CD_film` для DVD/VHS или `CS_blank` для пустых кассет), `template_image_url`, `packaging_mm` (default 10), `packaging_g` (default 30), `size_presets_json`, `price_presets_json`, `price_min`, `price_max`, `price_must_end_with` (default `"4"`), `defect_chips_json`, `title_rules_json`, `annotation_template`, `annotation_use_br` (bool, default `False` — заменять `\n` на `<br>` только при отправке в Ozon; в локальной БД/UI всегда `\n`), `bundle_prompt_template`, `constants_json` (фиксированные константы: ТН ВЭД `22232`, `23536`, `9300` и др.), `fallbacks_json` (заглушки, если пусто: `85` «Нет бренда», `4182` «Не указан», `4184` `978-5-0000-0000-0`, `23273` дефолт и др.), `field_rules_json` (внутренний стандарт магазина поверх схемы Ozon: по каждому полю/атрибуту задаётся уровень обязательности `shop_required` / `shop_recommended` / `optional`, режим автозаполнения и скрытия фиксированных констант в спойлер «Служебные поля»), `attribute_mapping_json` (связка полей ядра с `attribute_id` Ozon), `append_missing_attrs_to_annotation` (bool, default `False`), `max_photos_single` (default 8), `max_photos_bundle` (default 15).
   - `ozon_category_attributes` (кэш метаданных атрибутов категории Ozon для валидации, формы не-книг и русского маппера ошибок): `(ozon_category_id, ozon_type_id, attribute_id)` PK, `name`, `attr_type`, `is_required` (bool), `is_collection` (bool), `max_value_count` (int, default 0), `is_aspect` (bool, default `False`), `category_dependent` (bool, default `False`), `attribute_complex_id` (int, default 0), `complex_is_collection` (bool, default `False`), `dictionary_id` (int), `prompt_value_ids_json` (nullable JSON со списком ID последней полной загрузки словаря для промпта), `updated_at`.

10. **Справочники Ozon (с привязкой к `(ozon_category_id, ozon_type_id, attribute_id)`, общие для 4 кабинетов):**
    - `ozon_dictionary_cache`: `(ozon_category_id, ozon_type_id, attribute_id, dictionary_value_id)` PK, `value_text`, `normalized_text`, `has_picture` (bool, default `False`, правила подтверждения в §6.3), `used_in_shop` (bool — приоритет значений из своих карточек), `updated_at`. **Важно:** ID словарей `7` («Издательство») и `85` («Бренд») не совпадают для одного и того же издательства и кэшируются строго раздельно; `category_dependent=true` словари (`8229`, `22232`, `9236`, `9300`) кэшируются строго в разрезе `(ozon_category_id, ozon_type_id)`.
    - `ozon_dictionary_misses` (отрицательный кэш): `(ozon_category_id, ozon_type_id, attribute_id, normalized_query)`, `checked_at` (TTL `OZON_NEGATIVE_CACHE_TTL_DAYS`, default 60 дней).
    - `aliases`: `(ozon_category_id, ozon_type_id, attribute_id, normalized_source_text)` PK → `dictionary_value_id`, `resolved_text`, `is_stale` (bool — самолечение при отказе Ozon).

11. **`background_jobs`** — персистентная очередь задач в БД:
    - `id`, `job_type` (`recognize_item` / `ozon_upload` / `ozon_restore` / `ozon_poll_task` / `ozon_catalog_sync`), `item_id`, `account_id`, `triggered_by_user_id` (nullable FK `users` — чтобы воркер знал, кого писать в `work_log` и `sku_allocations`), `payload_json` (включает `photos_hash` для защиты от устаревших ответов ИИ), `status` (`queued` / `running` / `done` / `failed` / `cancelled`), `attempts`, `error_message`, `created_at`, `started_at`, `finished_at`.
    - Индексы: `(status, job_type, created_at)` + два partial unique индекса (защита от двойного клика на уровне БД):
      - `(item_id, job_type) WHERE item_id IS NOT NULL AND status IN ('queued', 'running')` (задачи по карточке);
      - `(account_id, job_type) WHERE item_id IS NULL AND account_id IS NOT NULL AND status IN ('queued', 'running')` (задачи по кабинету, например `ozon_catalog_sync`).
    - Безопасный recovery при старте сервера: прерванные `recognize_item` и `ozon_poll_task` переводятся в `queued`, а прерванные `ozon_upload` / `ozon_restore` сначала сверяют статус с Ozon по `last_task_id` / `offer_id` / `ozon_product_id` (иначе переводятся в `failed` с кнопкой проверки/повтора, исключая слепую повторную отправку).

12. **`work_log`** и **`ai_usage_log`**:
    - `work_log`: `id`, `user_id`, `item_id`, `account_id`, `operation_type` (`create` / `restore_renamed` / `restore_kept_sku`), `offer_id`, `created_at` (сводка смены и тихий сбор истории под автоподсчёт выработки в v3).
    - `ai_usage_log`: `id`, `item_id`, `model`, `prompt_tokens`, `completion_tokens`, `estimated_cost_usd`, `status`, `created_at`. Индекс: `(created_at, status)`.

13. **Полнотекстовый поиск (`items_fts`):** виртуальная таблица SQLite FTS5, синхронизируемая с `items.search_text` (нормализованный текст с `ё→е`). Приоритет поиска: точное совпадение `item_isbns.isbn_clean` / `book_details.isbn_clean` / `offer_id` / `sku_history.old_offer_id` → FTS5 по словам в любом порядке → запасной проход `RapidFuzz` при опечатках.

---

## 4. Медиа-пайплайн и адаптер `MediaPublisher` (реализован в фазе 4; CDN-импорт и выгрузка — фазы 5 и 8)

- **Пофайловая загрузка.** `POST /api/items/{id}/photos` принимает одно multipart-поле `file`. При сохранении возвращает `201`, при повторе тех же байтов в ту же карточку возвращает прежнее фото с `200`. Лимит локальных фото определяется профилем категории и режимом комплекта. Мобильный экран приёмки (`frontend/src/intake/`) отправляет пачку пофайлово с прогрессом и повтором при обрыве Wi-Fi, а после мутаций фото обновляет карточку и её версию через `GET /api/items/{id}`.
- **Нормализация (вне event loop, единый CPU-семафор `MEDIA_MAX_CONCURRENT_JOBS = 2`):**
  1. Регистрация `pillow_heif.register_heif_opener()` при загрузке модуля. Временная копия и SHA-256 исходных байтов создаются одним проходом. Декодирование по содержимому выполняется внутри `with Image.open(...)`. Время съёмки берётся из EXIF и переводится в UTC, при отсутствии смещения используется `APP_TIMEZONE`. Ориентация применяется к пикселям.
  2. Готовая папка перемещается из `DATA_DIR/tmp_uploads/` в `DATA_DIR/uploads/{YYYY-MM}/{photo_uuid}/` перед фиксацией записи. Месяц определяется временем загрузки по `APP_TIMEZONE`. Папка содержит `orig.jpg` (JPEG 92%), `thumb.jpg` (до 400 px по длинной стороне) и `ai.jpg` (до 1600 px). В БД сохраняются относительные POSIX-пути. При старте сервер удаляет прерванные временные загрузки и сверяет незавершённые файловые операции с БД.
- **Перенос, обложка и удаление.** `POST /api/photos/{id}/move` принимает `{target_item_id, create_target?}`, меняет принадлежность и порядок без перезаписи файлов. Мобильный экран передаёт `expected_item_id` и `expected_account_id` при переносе, смене обложки и удалении. При переносе назначением служит черновик того же кабинета. С `create_target=true` клиент передаёт новый UUID v4, а API в одной транзакции создаёт черновик категории источника и переносит в него снимок. Повтор в то же назначение возвращает уже перенесённое фото. Мобильный экран показывает результат и позволяет открыть карточку назначения. Перенос в карточку, где уже есть этот снимок, возвращает `409`. `PUT /api/photos/{id}/cover` выбирает обложку. При удалении или переносе обложки выбирается первый оставшийся снимок по порядку. `DELETE /api/photos/{id}` удаляет запись и локальные файлы. Смена состава пересчитывает `photos_hash` и отменяет старую задачу распознавания. `GET /api/photos/{id}/file/{orig|thumb|ai}` отдаёт выбранный локальный JPEG только по сессии.
- **Заменяемый адаптер `MediaPublisher`:**
  - Интерфейс `get_public_image_urls(item, profile, mode, listing=...) -> list[str] | None`. `None` означает, что адаптер не разрешил подставить шаблон в запрос.
  - **MVP (`TemplateUrlPublisher`).** Режим `create` возвращает `[profile.template_image_url]` для нового листинга без `ozon_product_id`. Режим `restore_reset` разрешает шаблон на чекпоинте `unarchived` внутри восстановления. Исходный URL сохраняется в `last_pushed_template_url`, а `last_pushed_template_cdn_url` обновит обработчик шага 8.1 после подтверждения Ozon. При обычном обновлении существующего товара обработчик шага 8.1 точечно читает актуальные изображения Ozon по §6.4.
  - **v2 (`S3MediaPublisher`):** загружает обработанные файлы `ozon_ready` в российский S3 (Selectel / Timeweb / Yandex) через `boto3` и дописывает шаблонное предупреждение — без изменения остального кода.
- **Старые фото из Ozon:** не скачиваются на диск; хранятся только CDN-ссылки (`photo_role = "ozon_remote"`).

---

## 5. Конвейер распознавания, слияния и клонирования

На шаге 6.2 загрузка фото запускает локальную проверку книжного штрихкода вне event loop с ограничением медиа-задач. Vision и LLM запускаются отдельно по кнопке «Распознать» через `background_jobs` с лимитом `AI_MAX_CONCURRENT_JOBS`.

1. **Локальный штрих-код (`zxing-cpp`, ~0.2 сек):** декодированный в память `PIL.Image` передаётся напрямую в `zxingcpp.read_barcodes(pil_img)` (без проблем с кириллическими путями на Windows); фильтрация строго по книжным префиксам `978`/`979` + валидация контрольной цифры + конвертация ISBN-10 ↔ ISBN-13. Все найденные разные ISBN сохраняются в `item_isbns` (один выбирается главным `is_primary=True` для атрибута Ozon, остальные доступны для внутреннего поиска без дописывания в аннотацию).
2. **Поиск по ISBN.** Сервер проверяет обе эквивалентные формы ISBN в локальной БД, включая дополнительные ISBN комплектов. ISBN-13 с префиксом 979 имеет только 13-значную форму. При ошибке контрольной цифры код остаётся видимым с предупреждением. Google Books и OpenLibrary получают валидный ISBN параллельно с ограничением в 4 секунды на провайдера. `field_meta_json.recognition.matches` содержит ссылки на локальные карточки и русские подписи для баннера. Разночтения с каталогами сохраняются в `field_meta_json.<поле>.catalog_conflicts`, предупреждения в `field_meta_json.recognition.warnings`. Имена авторов, переводчиков и иллюстраторов извлекаются из книжных полей. Справочное описание поступает в промпт для подготовки собственного текста.
3. **Vision + LLM (один комбинированный запрос через `AsyncOpenAI` + `httpx[socks]`):** сжатые фото `ai.jpg` (до 8 для одной книги / до 15 для комплекта) + справка из баз + правила `category_profiles` → строгий JSON (`Structured Outputs` + Pydantic): атрибуты, текстовый ISBN с титула, `annotation_plot` (или общая аннотация комплекта), предложенные дефекты, `warnings` по качеству фото.
   - `AiAdapter.recognize(prompt, image_urls, item_id=...)` принимает также встроенные `data:` URL. Для текстового запроса список изображений можно опустить. Возвращает `RecognitionResult` с атрибутами, ISBN, аннотацией, дефектами и предупреждениями. Схема и системная инструкция исключают `price`. При ответе с неизвестными JSON-полями адаптер отклоняет весь результат. Неизвестный сюжет возвращается как `null`.
   - До двух автоповторов через 2 и 5 секунд при сетевых сбоях, HTTP 429 и 5xx. Транспорт `httpx` для ИИ отдельно получает `AI_PROXY_URL` и не читает прокси из окружения.
   - Провайдер задаётся полным HTTP(S)-адресом `AI_BASE_URL`. Ошибка настройки адреса прерывает вызов до отправки данных и резервирования квоты.
   - Детерминированный `photos_hash` считается по отсортированным SHA-256 локальных фото, соединённым через `|`. Для пустого набора используется пустая строка. При удалении, переносе или добавлении фото активная задача `recognize_item` отменяется и восстанавливается предыдущий статус карточки. Для записи результата обработчик передаёт `recognition_job_id` в `apply_worker_fields`. Под блокировкой карточки проверяются статус задачи и её `photos_hash`, включая случай, когда исходный набор фото уже вернули.
   - Перед каждой попыткой, включая повторную, адаптер атомарно резервирует запись `ai_usage_log` в короткой транзакции. Все записи за календарный день `APP_TIMEZONE` учитываются в общем лимите `AI_DAILY_REQUEST_LIMIT`. Сетевой запрос выполняется после фиксации резерва. Итоговый статус и токены записываются отдельно. Повреждённые или отсутствующие счётчики записываются как `0` с сохранением валидного результата распознавания. Если шлюз возвращает корректную стоимость в USD в `usage.cost`, она сохраняется в `estimated_cost_usd`. Иначе поле содержит `0`.
   - При повторе успешно распознанного набора фото (без фото — того же ISBN) сервер возвращает `409` с `detail.reason=already_recognized`. После подтверждения клиент передаёт `repeat=true`. Пересборка аннотации доступна отдельно.
   - При поиске по ISBN без фото и без совпадений вызов ИИ пропускается. Для явного сброса текстов в этом случае задача завершается ошибкой до перезаписи полей.
   - Лёгкая кнопка **«Пересобрать аннотацию»** — текстовый запрос без повторной отправки фото. В список дефектов входят выбранные чипы и заполненная заметка.
4. **Слияние, сборка шаблонов (`services/templates.py`) и клонирование:**
   - Приоритет: `Человек (manual_locks)` → `Фото экземпляра` → `Базы (только пустые поля + подсказка конфликта в field_meta_json)`.
   - При повторе того же набора фото в режиме `keep_manual` новые значения Vision обновляют незаблокированные поля. Если Vision пропускает поле, сохраняется прежнее значение с этого набора фото, а разночтения с каталогами попадают в `catalog_conflicts`. Для источника `photo` метаданные поля `photo_source_hash` хранят отпечаток исходных фото, в том числе если при смене фото старое значение временно сохранено из-за сбоя каталога. Явный `reset_texts` применяет правила сброса и на том же наборе фото.
   - Снятие «замка» происходит автоматически при очистке поля; доступна кнопка «Вернуть вариант ИИ».
   - При перераспознавании: выбор «Заменить данные ИИ/баз, сохранить ручной ввод» (по умолчанию) или «Перезаписать всё текстом с нуля» (цену, вес и габариты ИИ не трогает никогда).
   - `templates.py` собирает `title` из `base_title` и признака дефекта. `title_rules_json.defect_suffix` задаёт суффикс, по умолчанию `(дефект)`. В `annotation_template` доступны `{annotation_plot}`, `{title}`, `{base_title}`, `{defect_chips}`, `{defect_notes}` и `{defects}`. Если в шаблоне нет `{annotation_plot}`, текст сюжета ставится перед шаблоном отдельным блоком. Локально сохраняются переносы строк `\n`. Ручные переопределения `title` и `annotation_final` сохраняются до снятия блокировки.
   - Сброс текстов учитывает `base_version` на момент постановки задачи. Более новые ручные правки сохраняют блокировки. Ошибка ИИ оставляет исходные тексты и блокировки целыми. При недоступности каталога заменяются только поля, для которых получены новые данные. Запись результата, снимка источников и статуса задачи `done` атомарна.
   - Клонирование партии (`POST /api/items/{id}/clone` для split-кнопки `Создать похожую | ▾`): принимает список выбранных полей `copy_fields` (включая опциональную цену/дефекты/название; фото, ISBN экземпляра и `offer_id` исключены всегда).

---

## 6. Интеграция с Ozon Seller API: реальные ID, ограничения, справочники, выгрузка и восстановление

> Все ID, форматы, коды ошибок и тайминги в этом разделе подтверждены живыми ответами 4-го тестового кабинета Ozon (`docs/ozon-samples/*.json`, 2026-12-06).

### 6.1. Реальная карта категорий и атрибутов Ozon (5 категорий)

| Код профиля                                     | Вариант / эпоха / подтип                             | `description_category_id` |   `type_id` | Обязательные `attribute_id` (`is_required=true`)                                                      | Ключевые особенности и отличия схемы                                                                                                                                                                                                                                                                                                                                                                                                            |
| ----------------------------------------------- | ---------------------------------------------------- | ------------------------: | ----------: | ----------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **`BK`**                                        | Букинистика `1942–2010` _(дефолт и при пустом годе)_ |               `200001485` | `971445087` | `8229` Тип, `85` Бренд, `23273` Направление, `4180` Название, `4182` Автор на обложке, `22232` ТН ВЭД | 68 атр. Есть `7` Издательство, `8857` Сохранность, `4051` Страницы, `8862` Возраст, 25 поджанров. Авто-дефолт `9236` = «Букинистика».                                                                                                                                                                                                                                                                                                           |
| **`BK`**                                        | Современные `2011+` (`BK_modern`)                    |               `200001483` | `971445087` | Те же 6 + **`4184` ISBN** _(7 полей)_                                                                 | 75 атр. **`7` Издательство отсутствует** (только `85` Бренд); +8 школьных/учебных полей. **Опасно оставлять `9236` пустым** — авто-дефолт Ozon = «Печать по требованию»!                                                                                                                                                                                                                                                                        |
| **`BK`**                                        | Антикварные `≤ 1941` (`BK_antique`)                  |               `200001486` | `971445087` | `8229`, `85`, `4180`, `4182`, `22232` _(5 полей; `23273` необязат.)_                                  | 39 атр. Отсутствуют 29 полей (`4051` Страницы, `8862` Возраст, ФГОС, все 25 поджанров). Есть `7` Издательство. Авто-дефолт `9236` = «Антикварная книга».                                                                                                                                                                                                                                                                                        |
| **`MG`**                                        | Букинистические `1942–2010` _(дефолт)_               |               `200001485` | `971445088` | `8229` Тип, `85` Бренд, `4180` Название, `22232` ТН ВЭД _(4 поля)_                                    | 40 атр. **`4182` необязателен**; `22405` «Направление в газетах, журналах» (`coll ≤ 4`); нет `22440` ISSN и `22443` Номер выпуска; есть `7`, `8857`, `23273`.                                                                                                                                                                                                                                                                                   |
| **`MG`**                                        | Современные `2011+` (`MG_modern`)                    |               `200001483` | `971445088` | Те же 4 + **`22440` ISSN**, **`22443` Номер выпуска** _(6 полей)_                                     | 38 атр. Нет `7` Издательство, **`8857` Сохранность** и `23273`; у `22440` нет официальной заглушки Ozon; авто-дефолт `9236` = «Печатная книга». _(Антикварная ветка `200001486 / 971445088` существует в дереве Ozon `disabled=false` — 39 атрибутов, схема подгружается через синхронизацию `ozon_category_attributes`.)_                                                                                                                                    |
| **`VN`**                                        | Пластинка виниловая                                  |                `46590429` | `971888493` | `8229` Тип, `22232` ТН ВЭД, `23536` Нужен код маркировки (`"false"`) _(3 поля)_                       | 35 атр. **Нет `85` Бренд**, **`4180` необязателен**. `102` Исполнитель (`dict=9`), `74` Издатель (`dict=8`, ≤ 3), `9281` Жанр (≤ 3), `9277` Год, `9298` Страна, `9300` Тип носителя (`is_aspect`, ≤ 3: `Виниловая пластинка`, `Виниловая пластинка Б/У`, `Мини-винил`), раздельные `20688` Сохранность винила и `22958` Сохранность конверта (`dict=124242917`). Нет полей диаметра/скорости.                                                   |
| **`CS`** _(боевой код редактируем, напр. `MC`)_ | Записанные аудиокассеты _(дефолт)_                   |                `46590429` | `392547272` | `8229`, `22232`, `23536` (`"false"`) _(3 поля)_                                                       | Та же схема, что у `CD` (33 атр.), с константой `9300` = `Audio MC (кассета)`. Альтернативные подтипы в `subtype_profiles_json`: VHS-фильмы (`46590429 / 392638730`, `9300` = `VHS (видеокассета)`) и чистые кассеты из «Электроники» (`17028647 / 970892542` аудио, `970892543` видео — 31 атр., **обязателен `85` Бренд**, есть `10282` Длительность и `10096` Цвет `is_aspect`, нет музыкальных/кино-полей).                                 |
| **`CD`**                                        | Музыкальный диск _(дефолт)_                          |                `46590429` | `392547272` | `8229`, `22232`, `23536` (`"false"`) _(3 поля)_                                                       | 33 атр. **Нет `85` Бренд**, **`4180` необязателен**. `102` Исполнитель (`dict=9`), `74` Издатель (`dict=8`, ≤ 3), `9281` Жанр (≤ 3), `9277` Год, `9298` Страна, `4311` Кол-во носителей, `9300` (`is_aspect=true`, ≤ 5, 11 значений: `CD`, `Audio MC (кассета)`, `MP3`, `SACD`, `DVD`, `Blu-ray` и др.). Нет сохранности и длительности.                                                                                                        |
| **`CD`** _(подтип `CD_film`)_                   | Фильм (DVD / Blu-ray / VHS)                          |                `46590429` | `392638730` | `8229`, `22232`, `23536` (`"false"`) _(3 поля)_                                                       | 45 атр. Нет `85` и `74`; `9300` (`is_aspect=false`, ≤ 5, 7 значений: `DVD`, `Blu-ray`, `3D Blu-ray`, `VHS (видеокассета)`, `CD` и др.); `107` Режиссер — свободная строка (`dict=0`), `127` Актер (`dict=9`). **Комплексные повторяемые группы (`complex_attributes`):** `9321` (фильм: `9322` Название, `9326` Год, `9327` Страна, `9328` Возраст, `9329` Описание, `9332` Длительность) и `9308` (дорожки: `9309` Язык, `9311` Тип перевода). |

**Ключевые проверенные ID и правила маппинга (основной поток `BK` и общие поля):**

- **Текст и лимиты:** `name` и `4180` («Название») — **строго ≤ 500 символов** (проверять локально до отправки: на 505 символах `/v1/product/import/info` ложно возвращает `imported`, а карточка падает асинхронно в `/v3/product/info/list` со `status_failed="imported"` и `status_tooltip="Не прошел валидацию"`). `4191` («Аннотация») сохраняет `\n` и `<br>` дословно (в БД/UI всегда `\n`, отправка `<br>` включается опцией `annotation_use_br`). `4182` («Автор на обложке») — несколько авторов через `;` без пробелов; дефолтная заглушка при отсутствии автора — `«Не указан»` (для сборников — `«Коллектив авторов»`).
- **Бренд (`85`) и Издательство (`7`):** издательство ищется в словаре `85` (`dict=28732849`, заглушка **`126745801`** = «Нет бренда»), а для `200001485` и `200001486` дополнительно резолвится **отдельно** в `7` (`dict=7`, заглушка **`123791`** = «Не указано»). `dictionary_value_id` между `7` и `85` никогда не переносятся (у одного издательства разные ID: например, `ДЕТГИЗ` = `426074` в `7` и `972978037` в `85`).
- **Персоны (`dictionary_id=9`):** общий гигантский словарь для `105` Автор, `112` Переводчик, `118` Иллюстратор (`BK`/`MG`), `102` Исполнитель (`VN`/`CD`), `127` Актер (`CD_film`).
- **ISBN (`4184`) и эпохи:** в `BK_modern` (`200001483`) `4184` обязателен — при отсутствии подсвечивается жёлтым и предлагается настраиваемая заглушка Ozon `978-5-0000-0000-0`.
- **Аспектные поля (`is_aspect=true`) и `9236`:** в `BK`/`MG` аспектны `9236` («Тип книги») и `9356` («Тип обложки»), в `VN`/`CD` — `9300` («Тип носителя»), в `CS_blank` — `10096` («Цвет товара»). Для `BK_modern` (`200001483`) атрибут `9236` нужно заполнять явно, чтобы Ozon не проставлял «Печать по требованию».
- **Подтверждённые компактные ID для `BK` (`200001485 / 971445087`):** `8229` → `971445087` («Печатная книга»); `22232` ТН ВЭД (8 значений) → дефолт **`971398243`** (`4901990000 - Прочие книги...`); `23273` Направление (**56 значений**, кэшируется целиком и передаётся в промпт ИИ); `9236` Тип книги (3) → **`15632820`** («Букинистика»); `8857` Сохранность (5) → `28288` Отличная / `28289` Очень хорошая / `28292` Хорошая / `28291` Удовлетворительная / `28290` Плохая; `9356` Тип обложки (16, напр. `75705` Мягкая / `75706` Твердый); `8862` Возраст (5: `28692..28700`); `4189` Язык (139: `57294` Русский, `57299` Не указан); `4389` Страна (267: `90295` Россия, `90308` СССР, `90297` Не указана).
- **Нехардкодируемые `category_dependent=true` словари:** числовые `dictionary_value_id` для `8229`, `22232` (у `MG` это группа `4902...`, не `4901990000`!), `9300` (`VN`/`CD`/`CD_film`), `9236` (`BK_modern`/`BK_antique`), `22405` (`MG`), `20688`/`22958` (`VN`) не хардкодятся, а подгружаются автоматически через `/v1/description-category/attribute/values` по паре `(description_category_id, type_id)` при первичной синхронизации настроек.

### 6.2. Справочники Ozon и правила подбора `dictionary_value_id`

- **Классификация словарей (на примере `BK`, 45 словарных атрибутов):**
  - _Гигантские (> 6000, `has_next=true` — только live-поиск + локальный кэш):_ `85` Бренд (`28732849`), `1` Серия (`4`), `7` Издательство (`7`), `105`/`112`/`118` Персоны (`9`).
  - _Средние и компактные (`≤ 267`, `has_next=false` — кэшируются целиком за 1 запрос):_ `4189` Язык (`139`), `4389` Страна (`267`), `23273` Направление (`56`), `9356` Обложка (`16`), `10755` Бумага (`12`), `22232` ТН ВЭД (`8`), `8857` Сохранность (`5`), `8862` Возраст (`5`), `9236` Тип книги (`3`), `22391` Аудитория (`2`) и 25 поджанров (`4–37`).
- **Реальное поведение `/v1/description-category/attribute/values/search`:**
  - Доступен ограниченному ключу (`HTTP 200`); ответ `{"result": [{"id", "value", "info", "picture"}]}` (без `total`/`has_next`).
  - **Минимум 2 Unicode-руны:** `0` или `1` символ → `HTTP 400` (`code: 3`).
  - **Регистр:** нечувствителен.
  - **Жёсткая чувствительность к `ё` / `е`:** `"Федоров"` и `"Фёдоров"` дают полностью непересекающиеся выдачи, причём в самом словаре Ozon написание непоследовательно (часть с `е`, часть с `ё`). В `services/dictionaries.py` при наличии `ё` или потенциальных `е/ё`-фамилий обязательно проверять оба варианта (оригинал + `ё→е`, а при пустом результате по `е` — подсказки/поиск с `ё` и локальная нормализация `ё→е`).
  - **Алфавитная сортировка и формат ФИО:** Ozon сортирует выдачу по алфавиту, а не по популярности (запрос одной фамилии `"Пушкин"` с `limit=10` забивается `"Пушкина..."`). Ozon понимает перестановку слов и инициалы (`"Пушкин А. С."`, `"Александр Пушкин"` → `567390: "Пушкин Александр Сергеевич"`). Поэтому всегда передавать `Фамилия + Имя/Инициалы` и `limit ≥ 50`.
  - **Массовые дубли `value` с разными `id`:** при одинаковом тексте (`"Семенов А."` — 7 разных ID) предпочитать запись с `used_in_shop=True`, затем с заполненным `picture` (`has_picture=True`) и меньшим `id`.
- **Цепочка резолвинга (для каждого соавтора/значения отдельно):**
  1. `aliases` (личные синонимы; при отказе Ozon помечаются `is_stale=True`).
  2. `ozon_dictionary_cache` — сначала строки с `used_in_shop=True` (автонаполняются при импорте и синхронизации каталога Ozon), затем остальные закэшированные словари. Нормализация (`ё→е`, перестановка «Фамилия Имя», транслит) + `RapidFuzz`: `≥ 95%` → зелёное, `75–94%` → жёлтое со списком кандидатов. **Защита от однофамильцев:** для людей (`105`, `112`, `118`, `102`, `127`) при разных инициалах никогда не ставится зелёный автоматически.
  3. Точечный поиск через `/v1/description-category/attribute/values/search` (для гигантских словарей) с сохранением найденного ID в `ozon_dictionary_cache`.
  4. `ozon_dictionary_misses` (отрицательный кэш, TTL `OZON_NEGATIVE_CACHE_TTL_DAYS`, 60 дней): запоминается `checked_at`; снимается сразу при синхронизации каталога, ручном выборе или по кнопке «Проверить снова».
  5. Результат резолвинга и выбранный пользователем `dictionary_value_id` сохраняются в `items.field_meta_json`. При отсутствии: для обязательного поля — `fallbacks_json` (жёлтое) или красная ошибка; для необязательного — пропуск (плюс опциональный переключатель дописывания в аннотацию без дубля текста).

- **Имена и ID на следующих шагах.** В 6.2 для распознавания и слияния читать имена из книжных полей в обеих формах (§6.3), учитывая ручные блокировки. В 7.1 резолвить каждое имя для своего атрибута и пары категории и типа, используя кэш и поиск Ozon. Подтверждённое соответствие сохранять в `items.field_meta_json`. В 7.2 показывать и редактировать имена из книжных полей, а выбранные ID и статусы брать из `field_meta_json`. После изменения имени, эпохи или подтипа проверять соответствия в актуальной паре. В 8.1 брать актуальный ID для каждого имени из подтверждённых соответствий. Для неизменённого импортированного значения можно переиспользовать исходный ID из атрибутов или снимка той же карточки после проверки имени, атрибута и исходной пары категории и типа. Строка в справочном кэше служит кандидатом для подбора. `4182` формируется из имён как текст.

### 6.3. Права API-ключа, синхронизация каталога, пулы артикулов и сетевая устойчивость

- **Подтверждённые права ограниченного ключа (`Product` + `Description Category`):** разрешены все рабочие методы — `/v1/description-category/*`, `/v3/product/list`, `/v3/product/info/list`, `/v4/product/info/attributes`, `/v1/product/info/description`, `/v2/product/pictures/info`, `/v3/product/import`, `/v1/product/import/info`, `/v1/product/import/prices`, `/v1/product/archive`, `/v1/product/unarchive`, `/v1/product/update/offer-id`. Устаревший `/v1/product/pictures/import` возвращает `HTTP 404` (фото обновляются строго через `/v3/product/import`).
- **Двухпроходная синхронизация каталога (`services/ozon_sync/`):** `POST /v3/product/list` без `offer_id` при `visibility="ALL"` **не возвращает старые архивные товары**, а при `visibility="ARCHIVED"` **не возвращает свежеархивные карточки (`sku=0`)**. Полный импорт обязан идти в **2 прохода** (`ALL` + `ARCHIVED`), дедуплицировать результаты по `product_id` и определять архивный статус строго по полям `archived` / `is_archived`, а не по имени прохода.
- **Первичный импорт, шаг 5.1.** Воркер FastAPI обрабатывает `ozon_catalog_sync` для выбранного кабинета. После сбора ID он точечно читает `/v3/product/info/list` и `/v4/product/info/attributes` пакетами. Если атрибуты не пришли из `ALL`, запрашивает недостающие ID с `ARCHIVED`. Поле `is_archived` из `info/list` имеет приоритет над `archived` из списка. Пакеты сохраняются отдельными короткими транзакциями после сетевых запросов. Повторный запуск сопоставляет по `(account_id, ozon_product_id)` и обновляет наблюдения Ozon с сохранением полей экземпляра и локальных артикулов.
- **Быстрое обновление, шаг 5.2.** `POST /api/catalog/sync?account_id=…` возвращает `202` с задачей `ozon_catalog_sync` в режиме `payload_json.mode="quick"` или с уже активной задачей кабинета. Два прохода списка сверяют ID и флаги. Карточка, которая остаётся в архиве по списку Ozon и локальному статусу, пропускается без запросов деталей. Среди архивных карточек атрибуты загружаются только для незнакомых `product_id`. При отсутствии атрибутов новой архивной карточки попытка повторится при следующем обновлении. Быстрый режим пропускает полную загрузку схем и справочников, а для значений, уже присутствующих в `ozon_dictionary_cache`, не повторяет точечные запросы `/values/search` (сохраняя прежний `has_picture`). Интерфейс читает прогресс через `GET /api/jobs/{job_id}`, при перезагрузке подхватывает последнюю задачу кабинета.
- **Единый поиск.** `GET /api/catalog?account_id=…&q=…&only_archived=…&limit=…` возвращает название, артикул, статусы, URL обложки и доступность проверки фото (`can_check_photos` скрывается, если карточка занята восстановлением, переименованием артикула или активной задачей Ozon). Пустая строка даёт последние карточки, лимит по умолчанию 50. `SearchRepository` ранжирует точные совпадения перед FTS5 и запускает RapidFuzz при пустой выдаче обоих уровней. Архивный фильтр опирается на статус привязки выбранного кабинета.
- **Порядок записи пакета.** На SQLite транзакция начинается с `BEGIN IMMEDIATE` до первой выборки. По совпадениям `ozon_product_id`, `offer_id` и `pending_offer_id` в кабинете импорт получает только `item_id`. Через `lock_for_write` он сначала читает `Item` по `id`, затем читает привязки заблокированных товаров по `(item_id, id)`. В PostgreSQL обе выборки выполняются с `FOR UPDATE`. После них импорт проверяет занятость артикулов, актуальное состояние карточки и активные задачи выгрузки, восстановления и опроса. Незавершённое восстановление, активная задача, локальный черновик или мягкое удаление защищают карточку от обновления. В быстром режиме дополнительно сверяются ID и время изменения привязки и версия товара, прочитанные до сетевого запроса.
- **Данные экземпляра.** Импорт переводит сантиметры в миллиметры и килограммы в граммы с `dimensions_include_packaging=True`. Исходное название остаётся в `title`, суффикс `(дефект)` отделяется от `base_title`. Исходная аннотация хранится в `annotation_final` с переводами строк `\n`. Если она совпала с шаблоном магазина, чистый сюжет записывается в `annotation_plot`. При неясной границе между сюжетом и подвалом ставится `field_meta_json.annotation_plot.legacy_ozon_annotation` для ручной ревизии, а исходный текст сохраняется до правки аннотации. Фактические ID категории и типа и `barcodes` остаются в листинге, даже если для пары отсутствует профиль. Исходные ответы хранятся под ключами `list`, `info` и `attributes` в `item_raw_snapshots.raw_ozon_payload`.
- **Разбор цен и единиц.** Нулевой `old_price` в ответе Ozon (`"0.00"`) сохраняется как `NULL`. Проверка нуля выполняется до округления. Для `dimension_unit` и `weight_unit` импорт игнорирует регистр и пробелы по краям. Неизвестная единица оставляет пустыми только соответствующие поля габаритов или веса.
- **Авторы, переводчики и иллюстраторы.** При первичном импорте списки `book_details.authors_json`, `translators_json` и `illustrators_json` получают непустые имена без крайних пробелов из `105`, `112` и `118` соответственно. Если в `105` нет имён, импорт делит первое непустое значение `4182` по точке с запятой и пропускает пустые части. Исходные объекты с `dictionary_value_id` остаются в `extra_attributes_json` под ключом атрибута и в `raw_ozon_payload.attributes`. Повторный импорт сохраняет локальные книжные поля, включая ручные значения. API отдаёт сохранённые списки, поиск индексирует имена из строк и из поля `value` старых объектов Ozon. Потребители книжных полей должны понимать обе формы.
- **Год издания (`4081`).** При первичном импорте в `book_details.year` попадает только целое число в диапазоне API `0–9999`. Для недопустимого значения книжное поле остаётся `NULL`, а исходный атрибут сохраняется в `raw_ozon_payload.attributes`. Ответы карточки и списка представляют старый недопустимый год как `null` без записи в БД. Повторный импорт сохраняет локальные книжные поля, в том числе год, исправленный вручную.
- **Схемы и словари.** Целевые пары берутся из профилей, их эпох и подтипов с учётом переопределений кабинета. Включаются антикварные журналы (`200001486 / 971445088`). Импорт постранично загружает словари `8229`, `22232`, `9236`, `9300`, `22405`, `20688`, `22958` и словарь промпта `23273`, если они присутствуют в схеме пары и имеют `dictionary_id`. Значения, использованные в карточках, получают `used_in_shop=True`. Последующая загрузка словаря сохраняет этот признак. Для 23273 импорт атомарно фиксирует полный список активных ID после последней страницы. Конвейер распознавания догружает словарь при первом обращении к старому или неполному кэшу. При записи обновлённых значений импорт снимает отрицательный кэш по их нормализованному тексту в той же паре и атрибуте.
- **`has_picture` при импорте.** Приоритет имеет строка точного ID из загруженного словаря. Далее используется явно присутствующее поле `picture` в значении карточки. Если сведений ещё нет и текст содержит минимум два символа, поиск по тексту учитывает только строку с тем же `dictionary_value_id` в том же атрибуте и паре. Для найденной строки словаря или явно переданного `picture` в карточке непустое `picture` даёт `True`, пустое — `False`. Отсутствие точного совпадения или сведений о значении даёт `None` при сборе данных. При записи это сохраняет прежний `has_picture`, а новая строка получает `False` по умолчанию. В БД поле остаётся булевым, поэтому `False` может означать как пустой `picture`, так и отсутствие подтверждения для новой строки (ADR-017).
- **Операторский запуск.** Из корня репозитория при запущенном приложении `uv run python -m scripts.import_ozon_test` ставит в очередь импорт единственного кабинета `is_test=True` с реквизитами `OZON_TEST_*`. Скрипт и сервер используют одну конфигурацию `DATABASE_URL`. Статус доступен в `GET /api/jobs/{job_id}`. При `done` в `payload_json.result` доступны `added`, `refreshed`, `skipped`, `without_attributes` и результат проверки права `barcode_generation_allowed`. Порядок живой приёмки описан в [WORKFLOW.md](WORKFLOW.md), шаг 5.1.
- **Пакетная проверка пула артикулов (`services/sku/`):** при вводе брони диапазона (`pool_start..pool_end`) весь блок номеров проверяется локально (`ozon_listings.offer_id`, `pending_offer_id`, `sku_allocations`, `sku_history`) и по `work_log`. В Ozon отправляются пакеты максимум по 1000 артикулов через `POST /v3/product/info/list` (`{"offer_id": [...]}`, без `filter`/`visibility`). Этот метод гарантированно находит активные, скрытые/без фото, свежеархивные и старые архивные товары с точными `is_archived` и `is_autoarchived`. Неизрасходованный остаток пула переносится на следующую смену, при исчерпании пула автовыдача блокируется до новой брони, а копируемая сводка смены показывает выданный диапазон, остаток пула и отдельной строкой — восстановления со старым артикулом.
- **Различия контрактов ответов Ozon (учитывать в `ozon_client.py`):**
  - `/v3/product/list`: обёртка `{"result": {"items": [...]}}`, поля `product_id`, `archived` (нет `is_autoarchived`).
  - `/v3/product/info/list`: **нет обёртки `"result"`** (`{"items": [...]}`), поля `id`, `is_archived`, `is_autoarchived`, **`primary_image: list[str]`**, `images: list[str]`, `price`/`old_price`/`vat` в формате `"554.00"` / `"0.00"`.
  - `/v4/product/info/attributes`: обёртка `{"result": [...]}`, поля `id`, **`primary_image: str`** (строка, а не массив!), `images: list[str]`, `attributes`, без флагов архива и цен.
- **Сетевая устойчивость (`ozon_client.py`).** Для `RemoteProtocolError`, `ReadTimeout` и HTTP 429 клиент делает до трёх попыток с backoff 0,5 и 1 секунда. Для HTTP 429 клиент обрезает пробелы в `Retry-After` и разбирает целые секунды или HTTP-дату. Для невалидного заголовка действует обычный backoff. Суммарный бюджет пауз на один вызов API составляет 10 секунд. Он включает ожидание до первого запроса при действующем ограничении Ozon. Если пауза не укладывается в остаток бюджета, клиент сразу возвращает HTTP 429 с объяснением. Срок из `Retry-After` хранится в памяти процесса по `Client-Id` и учитывается при следующих вызовах, включая новые экземпляры клиента. `/v4/product/info/attributes` принимает не более `PRODUCT_BATCH_LIMIT` (1000) ID. Пустой список возвращает пустой результат без запроса.

### 6.4. Формат `vat`, пороги `old_price`, промо/штрихкоды, выгрузка, верификация и защита живых фото

- **Ставка НДС (`vat`), автоакции и платное продвижение:**
  - `vat`: строка-дробь в диапазоне `[0..1]` до 2 знаков после запятой; для «Не облагается» передаётся строго **`"0"`** (из `ozon_accounts.vat_rate`; в `/v3/product/info/list` возвращается `"0.00"`, `"NO_VAT"` отклоняется синхронно `HTTP 400`).
  - **Платное продвижение и автоакции:** при создании через `/v3/product/import` «Отзывы за баллы» выключены (`promotions: [{"is_enabled": false, "type": "REVIEWS_PROMO"}]`), а рекламные кампании/трафареты не подключаются (у ограниченного ключа нет прав на промо-API). При вызовах `/v1/product/import/prices` всегда передаётся `ozon_accounts.auto_action_enabled` (default `"DISABLED"`).
- **Складской `barcode` Ozon vs атрибут `4184` (ISBN):** в MVP верхнеуровневое поле `barcode` в `/v3/product/import` **не заполняется** (ISBN уходит только в атрибут `4184`), чтобы повторные б/у экземпляры одной и той же книги никогда не конфликтовали по уникальности штрихкода Ozon. При необходимости генерации штрихкода Ozon (`OZN...`) используется опциональный `ozon_accounts.auto_generate_barcode` (`POST /v1/barcode/generate`, права ключа проверяются на Шаге 5.1); в v3 при объединении со складом офлайн-зала в `barcode` может передаваться единый уникальный штрихкод физического экземпляра.
- **Проверка права на штрихкоды.** Импорт с включённым `auto_generate_barcode` ищет `/v1/barcode/generate` среди разрешённых методов ключа через `POST /v1/roles`. Отдельная проверка тестового ключа доступна через `uv run python -m scripts.import_ozon_test --check-barcode`. Генерация при выгрузке относится к шагу 8.1.
- **Точные пороги `old_price` (автоподбор гарантирует валидный минимум, чтобы Ozon не отклонял карточку; порог `400` / `10000` проверяется по `price`, не по `old_price`):**
  - при `price ≤ 400 ₽` (`discount_for_low_price_is_too_small`): `old_price - price > 20` ⇒ **`old_price ≥ price + 21`** (ровно `+20 ₽`, например `104→124` и `394→414`, отклоняется);
  - при `400 < price ≤ 10000 ₽` (`discount_for_average_price_is_too_small`): `(old_price - price) / old_price > 5%` ⇒ **`old_price ≥ floor(price / 0.95) + 1`** (например `504→529` отклонено, `504→531` принято; `1004→1054` отклонено, `1004→1058` принято);
  - при `price > 10000 ₽`: `old_price - price > 500` ⇒ **`old_price ≥ price + 501`** (при авторасчёте `max(round(price * (1 + markup_pct/100)), min_valid_old_price)` с наценкой `25%` всегда проходит с запасом);
  - сброс `old_price`: `"0"` в `/v1/product/import/prices`, `""` в `/v3/product/import`.
- **Стратегия отправки цен и верификации (важно против «ложного `imported`» и «карантина цен»):**
  - Основной путь — передавать `price` и `old_price` внутри `/v3/product/import`, предварительно валидируя `name ≤ 500` и пороги `old_price` локально.
  - `/v1/product/import/info` возвращает `status="imported", errors=[]` даже при асинхронном провале `name > 500` или невалидном `old_price` (а при неизменном payload — `status="skipped", errors=[]`, что нужно трактовать как штатный успех без ошибки). Поэтому после финала `task_id` обязательна **сверка фактического состояния и цены через `/v3/product/info/list`** (`statuses.status_failed == ""`, проверка `price`/`old_price`, а также проверка `availabilities[].reasons[]` на **`id == 17` «Товар в карантине цен»** с выводом явной жёлтой плашки в UI: _«Товар попал в карантин цен — подтвердите цену в кабинете Ozon»_).
  - Точечный фолбэк на `/v1/product/import/prices` применяется только если после `/v3/product/import` цена не обновилась. Учитывать жёсткий per-item rate limit `/v1/product/import/prices` (`HTTP 429 code: 8` после ~10 вызовов на товар, включая неуспешные).
- **Светофор валидации и пакетная выгрузка:** валидация объединяет схему Ozon (`ozon_category_attributes.is_required`) и внутренние правила магазина (`category_profiles.field_rules_json`: `shop_required` → красный стоп, `shop_recommended` → жёлтое предупреждение). Красные ошибки блокируют отправку; жёлтые предупреждения не блокируют одиночную выгрузку, но в массовой выгрузке «Выбрать все готовые» действует **строгий режим** — попадают только полностью зелёные или лично подтверждённые (`review_confirmed=True`) карточки. Отправка через `background_jobs` по одной с паузами; опрос `task_id`: `3 → 10 → 30 сек`, далее `ozon_processing` раз в 2 минуты (до 15 мин) + ручная кнопка «Проверить статус».
- **Фото (внешний URL vs CDN round-trip) и переход `ozon_needs_photos → ready`:**
  - Робот Ozon скачивает внешний JPEG `template_image_url` за ~30–90 сек (пока идёт скачивание, сырой URL лежит в `images` при пустом `primary_image: []`; после обработки Ozon переносит его в `primary_image: ["https://ir.ozone.ru/s3/..."]` с `images: []`, `sku > 0`, `moderate_status="approved"`, даже пока `is_created=false`).
  - Передача существующих CDN-ссылок `ir.ozone.ru` в `primary_image` (строка) + `images` (остальные, без дубля `primary_image`) проходит `/v3/product/import` и модерацию 1-в-1 без ошибок.
  - **Источник правды по фото — строго `/v3/product/info/list`** (не `/v2/product/pictures/info`, который на тестовом кабинете возвращал `{"items": []}` даже при уже готовом `primary_image` на `ir.ozone.ru`).
  - **Порог готовности.** Сотрудник оставляет шаблон и добавляет хотя бы один живой снимок. При первичном импорте и последующих проверках активная карточка получает `ready` и `has_live_photos=True`, когда в полном ответе Ozon есть минимум два разных URL `https://ir.ozone.ru` суммарно по `primary_image` и `images`. Повтор одного URL считается один раз. При полном ответе с нулём или одним таким URL карточка получает `ozon_needs_photos`, даже если поменялся URL обложки. Архивная карточка сохраняет статус `archived`.
  - Полный ответ содержит оба массива `primary_image` и `images`. Допускаются пустые массивы, элементы должны быть непустыми строками. При неполном ответе импорт сохраняет `has_live_photos` и прежние ссылки существующей карточки. При первичном импорте CDN-ссылки из `/v4/product/info/attributes` при неполном наблюдении могут заполнять превью. Для расчёта готовности используется `/v3/product/info/list`.
  - Шаг 5.2 использует `read_photo_observation` из `backend.services.ozon_sync`. При `None` состояние фото сохраняется. Для полного ответа `PhotoObservation.classify` возвращает готовность и, при наличии сведений, новый CDN-адрес шаблона. После отправки внешнего шаблона один CDN-снимок в обложке можно сохранить в `last_pushed_template_cdn_url` до `is_created=true`. История шаблона нужна для записи этого адреса, а порог готовности определяется количеством ссылок (ADR-016).
  - `POST /api/catalog/{item_id}/check-photos?account_id=…` для `ozon_needs_photos` читает `info/list` по одному `product_id` и возвращает `checked`, `incomplete` или `unavailable`. Перед записью карточка и привязки блокируются в порядке `Item → OzonListing`. Изменившаяся привязка, версия товара, чекпоинт или активная задача блокируют запись. При неполном ответе точечная проверка оставляет запись без изменений.
  - **Защита живых фото.** Перед обновлением **любой карточки с `ozon_product_id IS NOT NULL`** выполняется точечный запрос `/v3/product/info/list`, за исключением явного сброса старых фото при восстановлении из архива. При обновлении атрибутов карточки с живыми фото передаются её актуальные CDN `primary_image` и `images`. Защита действует и при одном живом снимке.
- **Расшифровка ошибок:** сопоставление кодов ошибок Ozon (`errors` и `statuses.status_failed` / `status_tooltip`) с `ozon_category_attributes` / `attribute_mapping_json` и подсветка проблемного поля на русском + спойлер «Техдетали» (сырой JSON).

### 6.5. Пошаговое «Восстановление» с идемпотентными чекпоинтами (обновлённый порядок)

1. При открытии архивной карточки переменные поля (цена, дефекты, название, аннотация) принудительно помечаются жёлтым в `field_meta_json`; `dimensions_include_packaging=True`.
2. Пересчёт `old_price` по формуле `ozon_accounts` от новой цены (с учётом всех 3 порогов: `≥ price + 21` при `≤ 400 ₽`, `> 5%` от `old_price` при `400..10000 ₽`, `≥ price + 501` при `> 10000 ₽`).
3. Пошаговое выполнение с предварительной сверкой состояния товара на Ozon по неизменному `ozon_product_id` (`/v3/product/info/list`) при повторе после сбоя сети/питания. **Почему атрибуты обновляются ДО смены `offer_id`:** Ozon блокирует `/v1/product/update/offer-id` на карточке с незаполненными обязательными атрибутами (`Не удалось обновить артикул. Исправьте ошибки по обязательным атрибутам...`), тогда как на валидной карточке переименование срабатывает за **`+0.37 сек`**:
   - **`unarchived`**: вывод из архива (`POST /v1/product/unarchive`, пропускается идемпотентно, если `is_archived=False`).
   - **`attributes_submitted`**: отправка `POST /v3/product/import` **под старым `offer_id`** — заполнение всех актуальных обязательных атрибутов, обновление текстов, цены/`old_price` и сброс старых фото прошлого экземпляра на `[template_image_url]` → получение `last_task_id`, ожидание финала `imported` (или `skipped`) + сверка в `/v3/product/info/list` (`status_failed == ""`, проверка цены с фолбэком на `/v1/product/import/prices` при необходимости).
   - **`offer_id_updated`**: смена старого артикула (`POST /v1/product/update/offer-id`: `old_offer_id → pending_offer_id`, длина 1..50 символов; выполняется только если старый артикул не соответствует стандарту магазина), запись в `sku_allocations` и `sku_history`. Если на Ozon `offer_id` уже равен `pending_offer_id`, чекпоинт продвигается идемпотентно без повторного запроса. (При коллизии Ozon возвращает `HTTP 200` с `errors: [{offer_id, message}]` — обязательно проверять массив `errors`!)
   - **Финал** (`restore_stage = 'none'`, `workflow_status = 'ozon_needs_photos'`, запись в `work_log`) фиксируется только после прохождения всех шагов и подтверждения `task_id` / `offer_id` на стороне Ozon.
4. Если Ozon API возвращает невосстановимый отказ на смену старого `offer_id` или устаревшей категории — показывается запасная кнопка **«Создать новую карточку на основе архивной с новым артикулом»**.

---

## 7. Надёжность и бэкапы

- При первом запуске сервера за день и далее периодически фоновым планировщиком (`BackupScheduler`, проверка раз в час при непрерывной работе сервера), если последнему бэкапу > 24 часов, выполняется безопасный горячий бэкап SQLite через `VACUUM INTO` в `DATA_DIR/backups/app_YYYY-MM-DD.db` (с предварительным удалением незавершённого временного файла `.tmp`, атомарным переименованием и нормализацией POSIX-пути на Windows; хранятся последние `BACKUP_KEEP_COUNT` копий + API `/api/backups`, `POST /api/backups`, `GET /api/backups/latest/download` и `GET /api/backups/{filename}/download` для кнопки «Скачать бэкап» в настройках).
- Сырые фото `DATA_DIR/uploads/` в MVP хранятся только локально; перенос готовых фото в постоянный S3 запланирован на v2.
- Автосохранение на фронтенде: попольный `PATCH` с debounce, однополосная очередь отправки (без гонок запросов) + временный буфер в `localStorage` при обрыве Wi-Fi.
