# PLAN.md — Пошаговый план разработки MVP

> **Правило работы:** `1 шаг = 1 чистый чат + автотесты (pytest) + git commit`.
> Перед началом шага читай `AGENTS.md`, `docs/SPEC.md` и `docs/ARCHITECTURE.md`. После выполнения ставь `[x]` и кратко фиксируй итог.

---

## Фаза 0. Инициализация окружения и каркас репозитория

- [x] **0.1.** Инициализировать проект Python 3.12 через `uv` (`pyproject.toml`, `uv.lock`) с зависимостями: `fastapi`, `uvicorn`, `python-multipart`, `sqlalchemy[asyncio]`, `aiosqlite`, `alembic`, `pydantic-settings`, `httpx[socks]`, `openai`, `pillow`, `pillow-heif`, `zxing-cpp`, `rapidfuzz`, `qrcode`, `pytest`, `pytest-asyncio`. _(Итог: создан `pyproject.toml`, `uv.lock` на 47 пакетов, закреплён `.python-version` = `3.12`, настроен `pytest-asyncio`; импорт всех ключевых библиотек проверен на Python 3.12.16.)_
- [x] **0.2.** Развернуть минимальный каркас `backend/` (FastAPI + `/api/health` + загрузка всех переменных `.env.example` через `config.py`) и `frontend/` (Vite + React + TypeScript + Tailwind) со сборкой в `frontend/dist` и раздачей через FastAPI на `:8000` (строгий SPA fallback: изоляция `/api/*` и `/media/*`, `Cache-Control: no-cache` для `index.html`, защита от path traversal). _(Итог: созданы `backend/config.py`, `backend/main.py`, `frontend/` на Vite + React 19 + TS + Tailwind v4 со сборкой в `frontend/dist`; покрыто 14 тестами `pytest`.)_
- [x] **0.3.** Настроить генерацию TypeScript-типов из `app.openapi()` FastAPI через `openapi-typescript` (`npm run generate:api`, без поднятия сервера) и базовый запуск `uv run pytest`. _(Итог: добавлены `scripts/export_openapi.py`, `frontend/scripts/generate-api.mjs` и dev-зависимость `openapi-typescript` v7; команда `npm run generate:api` генерирует `frontend/src/api/schema.d.ts` напрямую из `app.openapi()`, `App.tsx` переведён на сгенерированный тип `HealthResponse`, устранено предупреждение `pytest-asyncio` в `pyproject.toml`; `uv run pytest` (18 тестов) и `npm run build` проходят чисто.)_

---

## Фаза 1. Разведка 4-го тестового кабинета Ozon API (КРИТИЧЕСКИЙ ШАГ)

- [x] **1.1.** Написать разведочный скрипт `scripts/probe_ozon.py` (строго против `OZON_TEST_*` из `.env`), который сохраняет реальные JSON-ответы в `docs/ozon-samples/` и проверяет:
  - дерево категорий (`description_category_id`, `type_id`) и полный список атрибутов (обязательность, коллекции, `dictionary_id`) для всех 5 категорий: книг (`BK`), журналов (`MG`), винила (`VN`), кассет (`CS`), CD/DVD (`CD`) + лимиты `name` и переносы строк в «Аннотации»;
  - работу серверного поиска по справочникам (`/v1/description-category/attribute/values/search`): доступность ключу, минимальная длина строки, чувствительность к регистру/`ё`, точный формат записи ФИО авторов в Ozon и реальные размеры словарей;
  - метод пакетной проверки занятости `offer_id` с гарантированным захватом активных, архивных и карантинных карточек (`visibility="ALL"` / `"ARCHIVED"`);
  - права ограниченного API-ключа на `unarchive`, `update/offer-id`, создание/обновление карточек и передачу цен (`/v1/product/import/prices`), тайминги между `unarchive` и `update/offer-id`, коды отказа при запрете смены старого `offer_id`;
  - круговой цикл CDN-ссылок `images`/`primary_image` при повторном обновлении карточки, доступность внешнего `template_image_url` для робота Ozon, формат `vat` («Не облагается») и точные пороги валидации `old_price` на дешёвых книгах. _(Итог: создан `scripts/probe_ozon.py` и 8 тестов в `backend/tests/test_probe_ozon.py`; сохранены 19 обезличенных фикстур и подробная сводка с 8 согласованными решениями в `docs/ozon-samples/README.md` для Шага 1.2; подтверждены права ключа на все рабочие методы включая `unarchive`, `update/offer-id` и `/v1/product/import/prices`, выявлены 3 эпохальные категории книг `200001485/200001483/200001486`, чувствительность `/values/search` к `ё`, требование валидных обязательных атрибутов до `update/offer-id`, перезапись внешнего URL в `ir.ozone.ru` и точные пороги `old_price` `> 20 ₽` при цене `≤ 400 ₽` и `> 5%` от `old_price` при `400..10000 ₽`.)_
- [x] **1.2.** По результатам `docs/ozon-samples/` обновить `docs/ARCHITECTURE.md` и `docs/DECISIONS.md` (зафиксировать реальные ограничения и ID атрибутов Ozon API). _(Итог: `docs/ARCHITECTURE.md` обновлён до v1.1 — уточнены поля таблиц `ozon_accounts`, `ozon_listings`, `category_profiles`, `ozon_category_attributes`, `ozon_dictionary_cache`, переписан раздел 6 с полной картой реальных `description_category_id`/`type_id`/обязательных `attribute_id` по 5 категориям и подтипам, правилами словарей, 2-проходной синхронизации, `vat`, порогов `old_price`, пост-верификации через `/v3/product/info/list`, детекции живых фото и обновлённым порядком `restore_stage`; в `docs/DECISIONS.md` добавлены `ADR-013`–`ADR-017` и уточнены `ADR-010`/`ADR-011`.)_

---

## Фаза 2. База данных, миграции, артикулы, воркер и бэкапы

- [x] **2.1.** Реализовать модели SQLAlchemy 2.0 (`users`, `items` с `field_meta_json`, `book_details`, `item_isbns`, `item_raw_snapshots`, `item_photos`, `ozon_accounts`, `ozon_listings`, `sku_counters` с PK `(account_id, category_code)`, `sku_allocations`, `sku_history`, `category_profiles`, `ozon_category_attributes`, `ozon_dictionary_cache`, `ozon_dictionary_misses`, `aliases` с `ozon_type_id`, `background_jobs` с двумя partial unique индексами активных задач по `item_id` и по `account_id`, `work_log`, `ai_usage_log`) и первую миграцию Alembic. _(Итог: созданы `backend/db/models.py` со всеми 19 моделями SQLAlchemy 2.0 и 64-битными `BigInteger` для внешних ID Ozon под будущий PostgreSQL, `alembic.ini`, асинхронный `backend/db/migrations/env.py` и ревизия `0001_initial_schema.py`; в `docs/ARCHITECTURE.md` встроен визуальный чертёж `Mermaid erDiagram` 4 контуров БД; покрыто 7 комплексными тестами в `backend/tests/test_db_schema.py` включая `compare_metadata == []`, компиляцию PostgreSQL DDL и оба partial unique индекса — всего 34 теста зелёные.)_
- [x] **2.2.** Настроить SQLite PRAGMAs (`WAL`, `busy_timeout=5000`, `foreign_keys=ON`), диалектные хелперы SQLite/PostgreSQL, мягкое удаление (`deleted_at`), попольный `PATCH` (field-level merge без ложных `409 Conflict` против фоновых воркеров) и `SearchRepository` на FTS5 (нормализация `ё→е`). _(Итог: реализованы `backend/db/session.py` с PRAGMAs и диалектными хелперами `BEGIN IMMEDIATE` / `FOR UPDATE` / `VACUUM INTO`, сервис `backend/services/item_patch.py` с мягким удалением/восстановлением, конкурентным мержем `PATCH` vs воркер, `manual_locks_json`, запретом записи `price` воркером, сверкой `photos_hash`, расчётом `old_price` и автосбросом `review_confirmed` при новых жёлтых предупреждениях, а также `backend/db/search.py` + миграция `0002_items_fts_search.py` с 3-уровневым поиском Exact → FTS5 `NFC`/`ё→е` → внецикловой `RapidFuzz`; покрыто 12 новыми тестами в `backend/tests/test_step_2_2_db_patch_fts.py` — всего 46 тестов зелёные.)_
- [x] **2.3.** Реализовать сервис артикулов (`services/sku.py`): транзакционный инкремент (`BEGIN IMMEDIATE` / `FOR UPDATE`), бронирование пула номеров (`pool_start..pool_end` на переходный период с Excel с переносом остатка и стопом на границе), проверка занятости локально (4 таблицы) и через протокол `RemoteSkuChecker`, сводка смены (диапазон + остаток пула + восстановления со старым артикулом), двухфазная смена `pending_offer_id → sku_history`. Покрыть тестами `pytest`. _(Итог: реализован `backend/services/sku.py` — транзакционный инкремент по `(account_id, category_code)` через `BEGIN IMMEDIATE` / `FOR UPDATE` с `populate_existing=True`, резолвинг префикса `profile_overrides_json → category_profiles.sku_code` с поддержкой кириллицы/Unicode `NFC`, бронирование пула Excel `pool_start..pool_end` с переносом остатка и жёсткой блокировкой на границе, проверка занятости по 4 локальным таблицам + протокол `RemoteSkuChecker` строго вне транзакций БД, перенос черновика между кабинетами `transfer_draft_to_account` и смена категории без возврата сгоревшего номера в счётчик, двухфазная смена `pending_offer_id → sku_history` и копируемая «Сводка смены» для Excel; также усилены `backend/db/session.py` [Unicode `upper`/`lower` в SQLite и трекинг flushed-записей] и `backend/services/item_patch.py`; покрыто 13 тестами в `backend/tests/test_step_2_3_sku.py` — всего 59 тестов зелёные.)_
- [x] **2.4.** Реализовать ежедневный горячий бэкап SQLite (`VACUUM INTO` в `DATA_DIR/backups/` с нормализацией путей Windows, ротация `BACKUP_KEEP_COUNT` копий + эндпоинт скачивания) и базовый каркас фоновой очереди `services/worker.py` + `api/jobs.py` (безопасный recovery прерванных задач при старте). _(Итог: реализованы `backend/services/backup.py` [горячий `VACUUM INTO` через `.tmp` + атомарный `replace`, очистка незавершённых `.tmp`, нормализация путей Windows, 24ч-проверка при старте, ротация `BACKUP_KEEP_COUNT`, no-op на PostgreSQL], `backend/api/backups.py` [`GET/POST /api/backups`, скачивание `/latest/download` и `/{filename}/download` с защитой от path traversal], `backend/services/worker.py` [`BackgroundWorker`, короткие транзакции, лимиты параллельности по типам задач, `enqueue_job` с защитой от двойного клика, безопасный `recover_interrupted_jobs` с поддержкой будущего Ozon-реконсайлера] и `backend/api/jobs.py` [`GET /api/jobs`, `/status`, `/{id}`, `POST /{id}/cancel`], интегрированные в `lifespan` `backend/main.py`; перегенерирован `frontend/src/api/schema.d.ts`, покрыто 9 тестами в `backend/tests/test_step_2_4_backup_worker.py` — всего 68 тестов зелёные.)_

---

## Фаза 3. Доступ, кабинеты Ozon и экран «Настройки»

- [x] **3.1.** Реализовать вход «PIN из `.env` + выбор имени сотрудника» с HMAC-подписанной (`APP_SECRET_KEY` / `DATA_DIR/.secret_key`) HttpOnly cookie на 30 дней и API управления пользователями.
  - Итог. Миграция `0003_seed_initial_admin` добавляет начальный профиль, React проверяет сессию при открытии, управление сотрудниками и защита рабочих API описаны в `ARCHITECTURE.md` §1. Вход принят владельцем, 87 тестов прошли.
- [ ] **3.2.** Реализовать API и UI настроек + шапку активного магазина:
  - Настройки используют сессию шага 3.1, а React открывает их после входа.
  - `ozon_accounts` (4 кабинета, цветная шапка, `vat_rate`, `auto_action_enabled`, `auto_generate_barcode`, формула и 3 порога `old_price`, `profile_overrides_json`, без хранения ключей в БД) + стартовый сид для тестового кабинета (`TS` + `BK/MG/VN/CS/CD` с реальными ID из Шага 1.2) + блок управления пулом артикулов смены для Excel;
  - `category_profiles` и `ozon_category_attributes` (редактируемые `sku_code`, `epoch_rules_json`, `subtype_profiles_json`, `field_rules_json`, `annotation_use_br`, `template_image_url`, пресеты цен/размеров, проверки цены, чипы дефектов, шаблоны заголовка/аннотации/комплекта, маппинг и заглушки обязательных полей, переключатель дописывания пропущенных полей, лимиты фото).

---

## Фаза 4. Медиа-пайплайн, базовый CRUD карточек и мобильная приёмка

- [ ] **4.1.** Реализовать `services/media.py` (пофайловый приём вне event loop под единым семафором `MEDIA_MAX_CONCURRENT_JOBS`, `register_heif_opener()`, `with Image.open()` против `WinError 32`, хранение в `uploads/{YYYY-MM}/{photo_uuid}/` с `as_posix()`, `thumb_400` и `ai_1600`, SHA-256 дедупликация, перенос фото с автообложкой и пересчётом `photos_hash`, адаптер `MediaPublisher`) и базовый `api/items.py` + `services/templates.py` (создание черновика сразу с `ozon_listings` активного кабинета, попольный `PATCH`, постановка в очередь `recognize_item`).
  - Роуты карточек и фото требуют сессию шага 3.1. `created_by` и `triggered_by_user_id` берутся из текущего профиля.
- [ ] **4.2.** Сверстать мобильный экран «+ Новый товар» (React + Tailwind): компактный переключатель категории (Книга по умолчанию + Журнал / Винил / Кассета / Диск), короткая напоминалка ракурсов, пофайловая загрузка пачки с прогрессом/повтором, ввод физических полей прямо с телефона (габариты/пресеты, вес, цена с пресетами и мягкими проверками, чипы дефектов, тумблер «Комплект (N шт.)» со встроенным сумматором страниц), кнопка «Распознать и следующая».

---

## Фаза 5. Импорт и синхронизация каталога Ozon + Поиск

- [ ] **5.1.** Реализовать `services/ozon_client.py` (асинхронный `httpx` с ретраями на `RemoteProtocolError`/`ReadTimeout`/`429`, подключение к `RemoteSkuChecker` из 2.3, проверка прав ключа на `POST /v1/barcode/generate`) и `services/ozon_sync.py` в `services/worker/`: фоновый 2-проходной импорт каталога выбранного кабинета (`ALL` + `ARCHIVED`, `ozon_remote` ссылки фото, `dimensions_include_packaging=True`, `raw_ozon_payload` в `item_raw_snapshots`, автосинхронизация `category_dependent`-словарей, автонаполнение `ozon_dictionary_cache` с `used_in_shop=True` и `has_picture`, автопереход `ozon_needs_photos → ready` строго по `/v3/product/info/list` с учётом `last_pushed_template_cdn_url`).
- [ ] **5.2.** Добавить кнопку «Обновить каталог с Ozon» (без затирания открытых локальных черновиков восстановления), точечную кнопку «Проверить фото» для карточек в статусе `ozon_needs_photos` и единый поиск (приоритет: `item_isbns` / `isbn_clean` / `offer_id` / `sku_history` → FTS5 → `RapidFuzz` + фильтр «Только архив»).

---

## Фаза 6. Конвейер распознавания и ИИ-адаптер

- [ ] **6.1.** Реализовать `services/ai_adapter.py` (`AsyncOpenAI` + `httpx[socks]` с `AI_BASE_URL`, `AI_PROXY_URL`, `Structured Outputs`, 2 автоповтора, `ai_usage_log`, дневной лимит `AI_DAILY_REQUEST_LIMIT` по `APP_TIMEZONE`, параллельность `AI_MAX_CONCURRENT_JOBS` в `services/worker/`).
- [ ] **6.2.** Реализовать `services/recognition.py`: `zxing-cpp` по `PIL.Image` в памяти (строго 978/979 + контрольная цифра + сохранение нескольких ISBN в `item_isbns` без дописывания в аннотацию) → локальная БД + Google Books/OpenLibrary (таймаут 3–4 сек, поддержка режима 0 фото при ручном/USB-вводе ISBN) → комбинированный Vision/LLM запрос (поля с передачей компактных словарей вроде `23273` «Направление» + `annotation_plot` + `warnings`, жёсткий запрет на `price`) → слияние по приоритету «Человек → Фото → Базы» с `manual_locks_json`, автоотменой устаревших задач по `photos_hash`, чистым перераспознаванием (2 режима) и лёгкой кнопкой «Пересобрать аннотацию». Покрыть тестами `pytest`.

---

## Фаза 7. Справочники Ozon и экран проверки на ПК

- [ ] **7.1.** Реализовать `services/dictionaries.py`: гибридный подбор по цепочке (`aliases` → `ozon_dictionary_cache` с приоритетом `used_in_shop` → точечный Ozon API `/values/search` с проверкой `ё`/`е` и tie-break по `has_picture` → `ozon_dictionary_misses` с TTL 60 дней), раздельный резолвинг `7` и `85`, учёт `category_dependent`-словарей по `(ozon_category_id, ozon_type_id)`, сохранение выбранных `dictionary_value_id` в `field_meta_json`, проверка каждого соавтора отдельно, `RapidFuzz` + защита от однофамильцев, самолечение `is_stale`, кнопка «Проверить снова». Покрыть тестами `pytest`.
- [ ] **7.2.** Сверстать рабочее пространство на ПК (React):
  - список смены активного кабинета со статусами, фильтрами («Сегодня», «Требуют внимания», «Ждут фото», «Корзина»), переносом черновика в другой кабинет до выгрузки и split-кнопкой `Создать похожую | ▾` (`POST /api/items/{id}/clone` с гибким выбором копируемых полей, без фото и артикула);
  - форма проверки карточки: светофор из `field_meta_json`, попольное автосохранение `PATCH` с однополосной очередью и `localStorage`-буфером, сумматор страниц для комплектов, кнопка «Вернуть вариант ИИ», живой счётчик символов, сборка `(дефект)` и аннотации через `templates.py`, ручное заполнение без ИИ.

---

## Фаза 8. Выгрузка по `task_id`, «Восстановление» и запуск в 1 клик

- [ ] **8.1.** Реализовать `services/upload_restore.py`:
  - одиночная выгрузка и строгий пакетный режим («Выбрать все готовые» — только зелёные или подтверждённые `review_confirmed=True`, отправка очередью по одной);
  - автоопрос `task_id` (`3 → 10 → 30 сек`, далее `ozon_processing` раз в 2 мин до 15 мин + ручная кнопка);
  - понятный маппер ошибок Ozon по `ozon_category_attributes` на поля формы + спойлер «Техдетали»;
  - пошаговое «Восстановление» с идемпотентными чекпоинтами `restore_stage` (предварительная сверка по `ozon_product_id`, `unarchived` → `attributes_submitted` под старым `offer_id` с ожиданием `task_id` и сверкой `/v3/product/info/list` → `offer_id_updated` и финал), запасная кнопка создания новой карточки при отказе API;
  - защита живых фото перед обновлением **любой** карточки с `ozon_product_id IS NOT NULL` (кроме явного шага сброса старых фото внутри сценария «Восстановление» из архива);
  - запись операций в `work_log`.
- [ ] **8.2.** Создать стартовые скрипты `start.command` (macOS + `caffeinate`), `start.bat` (Windows: UTF-8, проверка VC++ Redist, запрет сна и `QuickEdit Mode`), `scripts/build_release.py` (сборка релиза без Node.js для Windows) и экран QR-кода с выбором LAN IP.
- [ ] **8.3.** Провести сквозной прогон на 4-м тестовом кабинете Ozon (бронь пула артикулов, создание новой книги, комплекта, клонирование партии, пакетная выгрузка, импорт, восстановление из архива, защита живых фото) и зафиксировать готовность MVP.
