# Архитектура — текущее состояние

Последнее обновление: 2026-12-29 (notification_preferences — личные настройки
уведомлений по организациям и группам событий + фильтр ленты по организации).
Новая таблица `user_notification_preferences` (opt-out: отсутствие строки =
`enabled=true`, `disabled_groups=[]`; `UNIQUE(user_id, organization_id)`,
`ix_user_notification_pref_org_user`, FK `ON DELETE CASCADE`) и составной индекс
`ix_notifications_user_org_created (user_id, organization_id, created_at DESC)` на
`notifications` (миграция `f8a1b2c3d4e5`, `lock_timeout = '5s'`). Семь групп
`NotificationGroup` (`manager_checklists`, `subscription`, `employee_checklists`,
`employee_shifts`, `employee_tests`, `employee_adjustments`, `employee_penalties`)
покрывают все 9 `NotificationType` (`TYPE_TO_GROUP`; будущие неизвестные типы —
fail-open при `enabled=true`). Эндпоинты в `api/v1/notifications.py` (объявлены
до `/{notification_id}`): `GET /notifications/preferences` (все активные
организации пользователя одним запросом, `available_groups` по роли и активному
профилю доступа `checklist_instances ≥ view`, сортировка `lower(name), id`) и
`PATCH /notifications/preferences/{organization_id}` (атомарный PostgreSQL upsert
`INSERT ... ON CONFLICT DO UPDATE` со слиянием `disabled_groups` в SQL без гонок
двух тумблеров; не блокируется `SUBSCRIPTION_INACTIVE`; чужая org и `super_admin`
без членства/владения — `403 FORBIDDEN`). Фильтрация работает на всех четырёх путях
создания уведомлений (строка `Notification` не создаётся → отключаются и лента, и
push): async `create_notification` (`Notification | None`), async
`bulk_create_notifications` (1 batch-запрос без N+1), sync
`checklist_notification._add_notifications` (`skipped/no_recipients` в R2 при 0
получателях и для `employee`, и для `managers`) и sync `tasks/subscriptions._notify`
(без поломки `last_expiry_notice_days` и `SubscriptionEvent(auto_suspended)`).
Существующие `GET /notifications`, `GET /notifications/unread-count` и
`POST /notifications/read-all` получили опциональный query `organization_id`.
Подробности — `docs/tasks/notification_preferences/backend.md`.

Предыдущее обновление: 2026-12-27 (attach_existing_member — привязка существующего
пользователя в организацию). Два новых эндпоинта в `api/v1/organizations.py`
(зарегистрированы до параметризованных `/{org_id}/members/{member_user_id}`):
`GET /organizations/{org_id}/members/candidates` (поиск кандидатов с `search` по
`name`/`email`/`login`, экранирование `%`/`_`/`\` в `ILIKE`, пагинация `limit`/`offset`,
сортировка `lower(name) ASC, id ASC`, не блокируется подпиской) и
`POST /organizations/{org_id}/members/attach` (201, возвращает `MemberResponse`,
пишет `audit_logs` с новым `AuditAction.member_attach = "member.attach"`). Сервис
`services/member_account.py` (`list_attach_candidates`, `attach_member`) держит
единую серверную межтенантную изоляцию (`_visible_user_condition`): `super_admin`
видит всю платформу за вычетом `org.owner_id` и текущих участников; остальные
(`owner`/`admin`/обладатель `members:manage`) — только участников и владельцев других
активных организаций, где актор полный админ, плюс учётки с `created_by_org_id == org_id`
(чужие в `attach` → `404 USER_NOT_FOUND`). Соблюдены ADR-004 (`403` права/эскалация →
`402` подписка → `402` лимит → доменные проверки), ADR-001 (`400 OWNER_CANNOT_JOIN`),
ADR-006 (`409 ACCESS_PROFILE_REQUIRES_EMPLOYEE`, `404 ACCESS_PROFILE_NOT_FOUND`),
перехват гонки `uq_org_member` → `409 ALREADY_MEMBER`, сохранность `users.created_by_org_id`.
Схемы — `schemas/member_account.py` (`MemberCandidateResponse`,
`MemberCandidateListResponse`, `MemberAttachRequest`). Миграций нет. Подробности —
`docs/tasks/attach_existing_member/backend.md`.

Предыдущее обновление: 2026-12-09 (penalty_notifications — уведомление сотруднику о
штрафе). Новый `NotificationType.penalty_changed`: `services/penalty.py` создаёт его
сотруднику штрафа (`OrganizationMember.user_id`, owner не member — не получает) при
назначении, правке, снятии и восстановлении, в той же транзакции через
`notification_service.create_notification`; push уходит существующей Beat-задачей.
`organization_id` — организация штрафа; `title` по действию, `body` —
«<reason> — <сумма>» (`utils/money.format_money`: «1 500 ₽», копейки через запятую,
только если есть, не-RUB — кодом валюты; разделитель тысяч и пробел перед валютой —
неразрывные U+00A0); `payload` — `penalty_id`, `action`
(`created|updated|deleted|restored`), `amount_minor`, `currency`, `occurred_at`.
update/delete/restore читают штраф `SELECT ... FOR UPDATE` (+ `populate_existing`):
параллельный второй DELETE/restore ждёт коммита первого и получает 404/409, а не
второе уведомление. PATCH без фактического изменения `amount_minor`/`currency`/`reason`/`occurred_at`/
`shift_id`/`comment` уведомления не создаёт. Миграций нет (`type` — VARCHAR без CHECK),
API не менялся. Подробности — `docs/tasks/penalty_notifications/backend.md`.

Предыдущее обновление: 2026-12-09 (penalties_list — имя назначившего штраф для
страницы «Штрафы» админки). `PenaltyResponse` получил additive-поле `created_by_name`
(`User.name` по `created_by_user_id`, пользователь не найден — `"Unknown"`, как у
начислений) во всех ответах: список, деталь, создание, правка, восстановление.
`_build_penalty_payloads` (`api/v1/penalties.py`) добавляет назначивших в тот же
batch-запрос к `users`, что и сотрудников, — без N+1 (по образцу
`_build_adjustment_payloads`). `/my-penalties` не менялся, миграций нет. Там же:
`GET .../adjustments` получил query `type` (`AdjustmentType`: `credit` — `amount_minor > 0`,
`debit` — `< 0`) — фильтр по знаку на сервере, входит в общие условия списка, поэтому
`total` и пагинация считают отфильтрованные; другое значение — `422 VALIDATION_ERROR`.
Подробности — `docs/tasks/penalties_list/backend.md`.

Предыдущее обновление: 2026-12-09 (web_push — push через Firebase Cloud Messaging
для всех уведомлений ленты). Новая таблица `push_devices` (FCM registration token'ы
пользователя, до 10, уникальность по `md5(token)`), колонки
`notifications.push_status` (`pending|sent|skipped`, `NULL` у строк до фичи) и
`push_processed_at`. Beat `dispatch_push_notifications` (10 с) шлёт data-сообщения
FCM на все устройства получателя; `retry_push_delivery` — повтор временных ошибок;
`cleanup_stale_push_devices` (ежедневно 03:30 UTC) удаляет устройства без регистрации
60 дней. Временные ошибки FCM устройство не удаляют (`failure_count`/`last_error_at` —
мониторинг); сбой всей пачки (OAuth, соединение с FCM не установлено) возвращает
уведомления моложе 30 мин в `pending` с паузой 1–5 мин. SQL-движки — с
`hide_parameters=True`, Sentry — с рекурсивным `EventScrubber`. API: `GET /push/config`, `POST /push/devices`, `DELETE /push/devices/{id}`,
`GET /notifications/{id}`, необязательный `push_token` в `POST /auth/logout`. Код
`PUSH_DEVICE_NOT_FOUND` (404). Переменные `FIREBASE_CREDENTIALS_B64` (секрет),
`FIREBASE_WEB_VAPID_KEY`; без ключей push выключен. Зависимость `firebase-admin`
7.8.0. Миграция `a7b8c9d0e1f2`. Подробности — секция «Push через FCM (`web_push`)» ниже.

Предыдущее обновление: 2026-12-08 (checklist_notifications — напоминания по
чек-листам и эскалация руководителям). Две новые таблицы:
`checklist_notification_rules` (до 5 правил на шаблон: `anchor`
`after_start`/`before_end`, `offset_minutes` 1–1440, `recipient`
`employee`/`managers`, `position`) и `checklist_notification_jobs` (задания-снимки
правил по экземплярам, создаются на старте смены), колонка
`organization_settings.checklist_incomplete_notify` (default `true`). Шаблоны
чек-листов: `notification_rules` в POST/PATCH (PATCH — полный желаемый список) и в
GET (деталь и **каждый элемент списка — полный список правил**, не
`notification_rules_count`: правил ≤5 на шаблон, страница добирает их одним
запросом). Beat `dispatch_checklist_notifications` (60 с) шлёт
`checklist_reminder`/`checklist_overdue`, финализация чек-листов —
`checklist_incomplete`. `GET /notifications`: в элементе ленты новое поле
`organization_id` (`uuid | null`, дополнение аналитика по итогам admin-трека);
`total` в ответе уже был. Новые коды `CHECKLIST_NOTIFICATION_RULES_LIMIT`/`_RULE_DUPLICATE` (422),
`CHECKLIST_NOTIFICATION_RULE_NOT_FOUND` (404). Миграция `e1f2a3b4c5d6`.
Подробности — секция «Уведомления по чек-листам (`checklist_notifications`)» ниже.

Предыдущее обновление: 2026-12-08 (shift_personal_guard — персональная смена
участника организации только явно). `POST /shifts/start` принимает additive-поле
`personal_confirmed: bool = false`. Правило старта: без `organization_id` (или с
`null`/пустой строкой) пользователь, у которого есть хотя бы одна строка
`organization_members` в организации с `is_deleted=false` (роль любая; owner под
правило не попадает — он не member, ADR-001), получает `409
PERSONAL_SHIFT_NOT_CONFIRMED`, пока не передаст `personal_confirmed=true`.
Проверка (`services/shift.py::_is_member_of_active_org`) стоит в `start_shift`
сразу после контекстно-независимой проверки `geo_fallback_*` и до побочных
эффектов: до inline авто-финиша `_auto_finish_stale_for_user`, до
`SHIFT_ALREADY_ACTIVE` и до создания записи — отклонённый запрос БД не меняет.
`message` рассчитан на старые сборки, которые кода не знают и показывают его как
есть. `personal_confirmed=true` вместе с `organization_id` отбивает схема
`ShiftStartRequest` (`field_validator`) — `422 VALIDATION_ERROR` с
`validation=[{field: "body.personal_confirmed", ...}]`. Не участник организации
стартует персональную смену как раньше, флаг ему не нужен (`true` допустим).
Ручная смена админа (`POST /organizations/{org_id}/shifts`) всегда
организационная и не затронута; других путей создать смену с
`organization_id IS NULL` от имени самого пользователя в коде нет. Таблицы не
менялись, миграций нет. Подробности — `docs/tasks/shift_personal_guard/backend.md`.

Предыдущее обновление: 2026-11-09 (table_column_settings — личные настройки
пользователя). Новая таблица `user_preferences` (PK `(user_id, key)`, `value`
JSONB, FK на `users` ON DELETE CASCADE) и три эндпоинта
`GET/PUT/DELETE /users/me/preferences[/{key}]` — хранилище непрозрачных
JSON-значений по ключу (админка хранит в нём раскладку столбцов таблиц).
Новый код `409 PREFERENCES_LIMIT_REACHED`. Миграция `c7d8e9f00014`. Подробности —
секция «Личные настройки (`table_column_settings`)» ниже.

Предыдущее обновление: 2026-10-31 (access_profiles — профили доступа к
веб-кабинету организации, ADR-006 корня). Новая таблица
`organization_access_profiles` и nullable `organization_members.access_profile_id`
(FK ON DELETE SET NULL), каталог разделов `core/access_catalog.py`, guard
`ensure_permission(section, level)` вместо `ensure_admin_or_owner` во всех
операциях, относящихся к разделу кабинета. Миграция `a2fdde8505d1`. Подробности —
секция «Профили доступа (`access_profiles`)» ниже.

Предыдущее обновление: 2026-10-08 (payroll_breakdown — разделение начислений в
зарплатном отчёте). Новая таблица `payroll_adjustment_categories` (справочник
категорий ручных начислений организации, soft-delete по ADR-003, частичный
уникальный индекс `(organization_id, lower(name)) WHERE is_deleted = false`) и
nullable `payroll_adjustments.category_id` (FK ON DELETE SET NULL, без backfill —
старые начисления «Без категории»). Новый роутер `api/v1/adjustment_categories.py`
(`GET/POST/PATCH/DELETE /organizations/{id}/adjustment-categories[/{category_id}]`,
права как у `/adjustments`: owner/admin, не super_admin; запись — с проверкой
подписки). Начисления: `category_id` в create/update (PATCH отличает «не передано»
от `null`), `category_id`/`category_name` в ответах (имя и у удалённой категории),
фильтр `category_id=<uuid>|none`. Отчёт payroll — только additive-поля:
`base_amount_minor`/`overtime_amount_minor` (в `items`/`totals`/`breakdown`, точная
разбивка gross на атоме смены), `adjustment_accrual_minor`/`adjustment_deduction_minor`,
`adjustments_by_category`. Excel: «Сводка» разложена (за время/переработка,
доплаты/удержания, колонка на категорию), «Детализация» без всегда-нулевых колонок,
новые листы «Начисления и удержания» и «Штрафы» — строки из той же выборки, что и
агрегат (`fetch_report_adjustments`/`fetch_report_penalties`). Миграция `b1c2d3e4f5a6`.
Подробности — секция «Разделение начислений (`payroll_breakdown`)» ниже.

Предыдущее обновление: 2026-09-03 (фикс R2 — выбор планового окна для длинных
графиков). Прод-баг: `compute_scheduled_window` выбирал из трёх кандидатов
(вчера/сегодня/завтра) минимумом расстояния до **начала** окна по модулю —
для графика длиннее ~12ч от начала (например, 09:00–23:00) во второй половине
суток это расстояние оказывалось меньше до **завтрашнего** начала, чем до
сегодняшнего, хотя сегодняшнее окно ещё идёт. `is_schedule_startable` в
таком случае сравнивал `now` с завтрашним `next_start_at` и блокировал старт
(`422 SCHEDULE_WINDOW_CLOSED`) посреди рабочего дня. Правило исправлено: R2
сначала ищет кандидат, СОДЕРЖАЩИЙ `started_at` (`start <= started_at <=
end`), и только если такого нет (ранний приход до начала или окно уже
закрылось) — ближайшее будущее окно, как раньше. Ночные графики через
полночь и ранний старт (`early_start_minutes`) не затронуты — оба случая уже
и раньше разрешались через одну и ту же ветку (единственный валидный
кандидат/ближайший будущий). Изменение только в `services/work_schedule.py`
(`compute_scheduled_window`), API/модель/миграции не менялись.

Предыдущее обновление: 2026-09-02 (shift_timezone_display — единый контекст времени
смен). Все моменты времени в БД и API остаются timezone-aware UTC (`date-time`);
`ShiftResponse.organization_timezone: string | null` аддитивно передаёт текущую IANA-зону
организации для каждой организационной смены, а для персональной смены всегда `null`.
Сериализатор не обращается к БД: `GET /shifts` строит один batch-map
`organization_id → timezone` для смешанной страницы, `{org_id}`-маршруты используют уже
загруженную `Organization.timezone`, одиночные/mutation-маршруты разрешают одну зону на
смену. Снимок зоны в `shifts` не хранится; soft-deleted организация остаётся источником
контекста исторической смены. Клиент обязан отображать `started_at`/`finished_at`, паузы,
`scheduled_start_at`/`scheduled_end_at` и `edited_at` в этой IANA-зоне, не меняя UTC-момент.

| Семейство ответа | Timestamp-поля | IANA-контекст клиента | Стратегия запроса |
|---|---|---|---|
| `ShiftResponse` в `GET /shifts` | `started_at`, `finished_at`, pauses, `scheduled_*`, `edited_at` | `organization_timezone` строки; `null` → device для персональной смены | один batch по уникальным org id |
| `ShiftResponse` в self/detail/lifecycle | те же | `organization_timezone` строки | не более одного запроса зоны на org-смену |
| `{org_id}/shifts` list/detail | те же | текущая `Organization.timezone` и дублирующее поле строки | переиспользуется уже загруженная организация |
| manual shift / schedule change | те же | `organization_timezone` строки | один запрос зоны по route org |
| `/shifts/{shift_id}/checklists` list/detail | `created_at`, `completed_at`, item/photo `completed_at`/`captured_at`/`url_expires_at` | верхнее `organization_timezone`; `null` у персональной смены | один запрос shift→org и один запрос зоны, не по item/photo |
| org-scoped checklist registry, штрафы, корректировки, ставки/payroll, employee tests (`/organizations/{org_id}/...`, `employee_tests.py`) | их организационные моменты | `{org_id}`-контекст уже загруженной организации | один org-context на endpoint; строковый дубль не нужен |
| `/my/test-assignments`, `/my/test-assignments/{id}`, `/my/test-attempts/{id}` (`my_tests.py`, сотрудник — НЕ scoped по `{org_id}`, смешивает организации) | `due_at`, `started_at`, `submitted_at` | построчный `organization_timezone` на каждом `MyTestAssignmentOut`/`MyAttemptDetail` | список — один batch по уникальным `template.organization_id`; деталь назначения/попытки — один запрос зоны на ответ |

Предыдущее обновление: 2026-09-01 (shift_history_scope — фильтр контекста в истории
смен): `GET /shifts` и `GET /shifts/stats` получили два новых query-параметра —
`scope` (`all`/`personal`/`organization`, default `all`) и `organization_id` (UUID,
обязателен ровно при `scope=organization`) — клиент может запросить срез истории:
только персональные смены (`organization_id IS NULL`), только смены конкретной
организации, либо всё вперемешку как раньше. Обратная совместимость абсолютна:
параметр не передан ⇒ `scope=all` ⇒ поведение byte-for-byte прежнее — контракт для
мобильных билдов, которые о параметре не знают. Новый enum `ShiftHistoryScope`
(`models/shift.py`) — не персистится, только форма query-параметра. Членство в
организации НЕ проверяется и `403` не возвращается: выборка и так ограничена
`user_id = current_user`, поэтому чужую смену фильтр физически не может отдать —
`organization_id` без действующего членства (в т.ч. сотрудника, исключённого из
организации) просто даёт пустой список, а не ошибку — прошлые смены остаются
историей уволенного/исключённого сотрудника. `scope`/`organization_id` строго
комбинируются (по AND) с существующими `status`/`date_from`/`date_to`, формат
элемента ответа и `total`/`limit`/`offset` не менялись. Новый код `400 INVALID_SCOPE`
(по образцу соседнего `INVALID_STATUS`); связка `organization_id` без
`scope=organization` (или наоборот) — `400 VALIDATION_ERROR`, намеренно 400, а не
обычные 422 этого кода в других доменах. Оба эндпоинта переиспользуют один и тот же
сервисный хелпер (`services/shift._history_scope_condition`) для WHERE-условия — это
и есть гарантия, что `GET /shifts` и `GET /shifts/stats` при одинаковых фильтрах
описывают одно и то же множество смен. Домен не меняется, миграций нет. Подробности —
`docs/tasks/shift_history_scope/backend.md`.

Предыдущее обновление: 2026-08-31 (online_payments — онлайн-оплата подписки через
ЮKassa): владелец/admin организации оплачивают продление или апгрейд Стандарт→Премиум
картой из кабинета, подписка продлевается автоматически по факту поступления денег —
второй путь к тому же результату, что и ручное `POST /admin/.../subscription/extend`
(остаётся для оплат по счёту/корректировок). Три новые сущности: `billing_periods`
(справочник периодов продажи 1/3/6 мес со скидкой 0/5/10%, сидируется миграцией, не
редактируется из админки — как `plans`), `payments` (финансовый след, записи не
удаляются; `applied_at` — идемпотентность применения к подписке; `provider_payment_id`
частичный UNIQUE), `subscription_events` получил `payment_id` (nullable FK→payments) и
два новых значения `type`: `paid_online`/`payment_refunded`. **Расчёт сумм**
(`services/billing_calc.py`, чистые функции без БД/сети) — `compute_extend_amount`:
`base = price × months`, скидка считается в копейках и ЕЩЁ РАЗ округляется вниз до
целого рубля; `compute_upgrade_amount` — доплата за Стандарт→Премиум внутри уже
оплаченного периода: `(price(premium) − price(standard)) × months_remaining`, где
`months_remaining = ceil((current_period_end − now) / 30 дней)`, минимум 1 (единица
«месяц» для ceil не зафиксирована в ТЗ — выбраны calendar-независимые 30 дней, см.
открытый вопрос в `docs/tasks/online_payments/STATUS.md`); скидка периода к доплате не
применяется. Апгрейд доступен при эффективном статусе ∈ {`active`, `past_due`},
`plan_code=standard`, `current_period_end` не пуст — иначе `available=false` +
`reason` (`already_premium`/`not_applicable`/`no_paid_period`), общая функция
`services/billing._build_upgrade_option` переиспользована и витриной, и `checkout`,
чтобы условия доступности не могли разъехаться. **Интеграция** —
`services/yookassa_client.py` (API v3, HTTP Basic `shopId`/`secretKey`, `httpx`):
`create_payment`/`get_payment`, конвертация копейки↔рубль через `Decimal` (не float —
апгрейд даёт не всегда круглые суммы), `is_trusted_webhook_ip` — официальный список
сетей ЮKassa для вебхука, захардкожен в модуле (не ENV — это контракт провайдера, а не
конфигурация деплоя), низкоуровневые `_create_payment_request`/`_get_payment_request`
изолированы для мокания в тестах (паттерн `email_sendpulse._send_email_request`).
**Применение платежа** (`services/billing.py::apply_payment`) — единая функция для
вебхука и поллинга: `SELECT ... FOR UPDATE` по строке подписки организации, ЗАТЕМ
`session.refresh(payment)` (перечитывание платежа ПОСЛЕ захвата лока — конкурентный
вызов, дождавшийся снятия лока, обязан увидеть уже закоммиченный `applied_at` под
READ COMMITTED), идемпотентный выход при уже заполненном `applied_at`; организация,
удалённая к моменту оплаты (`is_deleted`), получает `status=succeeded` без применения
(`applied_at` остаётся `NULL` — деньги пришли, решение ручное). Продление
(`kind=extend`) отсчитывает период от `max(now, current_period_end либо trial_ends_at)`,
а у отменённой подписки (`canceled`) — от `now`: остаток отменённого периода не
переносится ни на тот же, ни на другой тариф (tariff_start). **Вебхук**
(`POST /billing/yookassa/webhook`, публичный, без JWT) проверяет IP источника ДО
разбора тела (чужой → `403 FORBIDDEN` через переиспользованный `AccessError`, тело не
читается), затем ВСЕГДА перезапрашивает состояние платежа напрямую у провайдера
(`GET /v3/payments/{id}`) и сверяет `metadata.payment_id`/`organization_id`/`amount` с
нашей записью — расхождение логируется и НЕ применяется, ответ всё равно `200` (не
провоцировать ретраи провайдера). `refund.succeeded` помечает `payments.status=refunded`
и пишет `subscription_events` типа `payment_refunded` (НЕ `status_changed` — период не
трогается автоматически, отключать организацию при возврате решает super_admin вручную
через обычный `PATCH .../subscription`). **Поллинг статуса**
(`GET .../billing/payments/{payment_id}`) — для `pending` старше 10 секунд сервер сам
дёргает `reconcile_payment` (та же функция, что вебхук) и применяет платёж синхронно в
ответе на GET — страховка на случай опоздавшего/потерянного вебхука. **Read-only и
оплата**: все эндпоинты `billing/*` НЕ проверяются на `require_active_subscription` —
организация в `suspended` обязана иметь возможность заплатить (единственное исключение
из read-only, добавленное этой фичей поверх списка `tariffs/backend.md`). **RBAC**:
`org_owner`/`org_admin` — как у `GET .../subscription`; `GET .../billing/payments`
(список и деталь) дополнительно пропускают `super_admin` сквозным доступом
(`ensure_admin_or_owner` с дефолтным `allow_super_admin=True`); чужой платёж под
верно авторизованным org_id → `404 PAYMENT_NOT_FOUND` (существование не раскрывается).
**Тестовые платежи** (`YOOKASSA_MODE=test` → `payments.is_test=true`) реально
продлевают подписку, но исключены из `totals` реестра `GET /admin/payments` (агрегат
всегда `status=succeeded AND is_test=false`, независимо от переданных query-фильтров
`status`/`is_test`) и из MRR (который и так не читает `payments` — считается по
`subscriptions`/`plans`, поэтому тестовые платежи не могли бы туда попасть по
конструкции). Новые коды ошибок — `BILLING_DISABLED` 503, `PAYMENT_PROVIDER_ERROR` 502,
`PAYMENT_NOT_FOUND` 404, `UPGRADE_NOT_APPLICABLE` 409, `PAYMENT_AMOUNT_LIMIT` 422.
Миграции `9273787a791d`(billing_periods+seed)/`580829a12fff`(payments)/
`682bd9857504`(subscription_events.payment_id); `SubscriptionEvent.payment_id`
объявлен с `use_alter=True` (тот же паттерн, что `users.created_by_org_id` ↔
`organizations.owner_id`) — без этого `payments`↔`subscription_events` образуют
цикл FK-метаданных, который `Base.metadata.create_all`/`drop_all` (тесты) не может
топологически отсортировать. Подробности — `docs/tasks/online_payments/backend.md`.

Предыдущее обновление: 2026-08-27 (tariffs — тарифы и подписки организаций, ADR-004
«Доступ = роль × тариф»): два платных тарифа на организацию — Стандарт (5000 ₽/мес,
15 сотрудников, 3 точки, без штрафов и импорта тестов) и Премиум (10000 ₽/мес, без
лимитов, все фичи); всем предшествует бесплатный 14-дневный триал с функционалом
Премиума, выдаётся автоматически при `POST /organizations`. Три новые таблицы:
`plans` (справочник, сидируется миграцией, не редактируется из админки),
`subscriptions` (одна на организацию, хранит ТОЛЬКО ручные состояния
`trialing`/`active`/`canceled`), `subscription_events` (append-only журнал: кто,
когда, с какого тарифа на какой, на сколько месяцев, на какую сумму). Эффективный
статус (`trialing`/`active`/`past_due`/`suspended`/`canceled`) — чистая функция от
дат (`services/entitlements.py::compute_effective_status`), не колонка: `past_due` —
`GRACE_DAYS=7` суток после окончания периода/триала, ограничений нет, только
предупреждения; `suspended` — read-only. Слой энтайтлментов — `PlanFeature`
(`fines`/`test_import`, 1:1 с колонками `plans.feature_*`) и три проверки
(`require_active_subscription`/`require_feature`/`require_capacity`), реализованные
как обычные асинхронные функции сервисного слоя (а не буквальный FastAPI `Depends()`
— см. docstring `services/entitlements.py`: все ролевые проверки в этой кодовой базе
уже живут в сервисах, а не в `Depends()`, и порядок `403→402` из ADR-004 иначе было
бы не удержать), вызываемые СРАЗУ ПОСЛЕ существующей ролевой проверки в ~20
сервисных функциях по всей кодовой базе. Мягкий энфорсмент лимитов в трёх точках
роста (создание сотрудника, join по инвайту, создание точки) с grandfathering при
даунгрейде — существующие сверх лимита сущности не трогаются, блокируется только
добавление новых. Read-only режим блокирует все мутирующие org-эндпоинты, где есть
ролевая проверка `ensure_owner`/`ensure_admin_or_owner`, плюс `POST /shifts/start` с
`organization_id`, плюс `join_by_invite`; исключения — завершение/пауза/резюме
активной смены, мутации чек-листов активной смены (структурно не нуждаются в
проверке — уже ограничены статусом смены), выход/исключение участника, удаление
организации владельцем, любые операции `super_admin`. Организации, созданные
напрямую через ORM в тестах (без подписки), не ломаются: `require_active_
subscription`/`require_feature`/`require_capacity` — fail-open при отсутствии
строки `subscriptions` (в проде такого не бывает — гарантируется автосозданием +
data-миграцией). Celery-задача `notify_subscription_status` (ежедневно 08:00 UTC)
шлёт `subscription_expiring` за 7/3/1 день (антидубль `last_expiry_notice_days`) и
`subscription_suspended` один раз (сентинел `0` в том же поле — отдельной колонки
под идемпотентность в ТЗ нет); получатели — owner + admin-участники, employee про
тарифы не уведомляется никогда. Подробности — `docs/tasks/tariffs/backend.md`,
`docs/decisions/004-access-role-times-plan.md`.

Предыдущее обновление: 2026-08-27 (shift_geo_photo_fallback — старт смены по фото при
недоступной геолокации): в организации с `geo_check_enabled` сотрудник, у которого гео
физически недоступно (блок на уровне ОС, таймаут, неподдерживаемый браузер), может
стартовать смену снимком с камеры вместо координат. `POST /shifts/start` принимает
additive-пару `geo_fallback_photo_id` + `geo_fallback_reason` (только вместе, только
без координат, только org с геопроверкой, `work_location_id` обязателен — точку
называет сам сотрудник, сервер её лишь валидирует на org). Новая категория файла
`shift_geo_photo` (префикс `shift-geo-photos/`, 10 МБ, image-MIME, org-scoped;
загрузка — любой участник, чтение — владелец/admin/owner org/super_admin) —
`files.category` не native PG enum, поэтому схема категорий не мигрируется. Две
nullable-колонки на `shifts` (`geo_fallback_photo_file_id` FK→`files.id` SET NULL,
`geo_fallback_reason` VARCHAR(40), миграция `ac0ce20ba98d`); инвариант «смена
стартовала без геопроверки» ⇔ `geo_fallback_reason IS NOT NULL` — признак переживает
удаление фото. Фото «захватывается» (`is_attached=true`) в той же транзакции, что и
вставка смены, под `SELECT ... FOR UPDATE` — одно фото = одна смена; любой отказ старта
оставляет файл непривязанным (его подберёт чистка сирот). `ShiftResponse` +3
additive-поля (`geo_fallback`/`geo_fallback_reason`/`geo_fallback_photo_file_id`),
`GET /organizations/{id}/shifts` — query `geo_fallback` (true/false/не передан). Новый
код ошибки `422 GEO_FALLBACK_PHOTO_INVALID`. Настроек организации фича не добавляет —
фолбэк включён всегда (решение владельца). Подробности —
`docs/tasks/shift_geo_photo_fallback/backend.md`.

Предыдущее обновление: 2026-08-25 (test_assignment_unassign — снятие назначения теста
работает всегда + мягкое удаление шаблона прячет назначения из реестров): `DELETE
/organizations/{id}/test-assignments/{assignment_id}` больше не блокируется проверкой
`attempts_used > 0` (код `409 TEST_ASSIGNMENT_HAS_ATTEMPTS` упразднён) — снимает
назначение безвозвратно при любом `status`/числе попыток; попытки и их снимки
вопросов/вариантов уходят каскадом через существующие FK `ON DELETE CASCADE`
(миграция `9632b96364fd`), в той же транзакции удаляется уведомление `test_assigned`
этого назначения (`Notification.payload->>'assignment_id'`) — иначе тап по нему у
сотрудника вёл в `404`. Отдельно закрыт баг: `GET /my/test-assignments`(`/{id}`) и
`GET .../test-assignments` (админ) не фильтровали мягко удалённые (`is_deleted`)
шаблоны — сотрудник видел карточку удалённого теста, тап по которой падал в
`TEST_TEMPLATE_DELETED`. Теперь `/my/test-assignments` фильтрует
`TestTemplate.is_deleted IS FALSE` (в т.ч. в `total`), деталь удалённого назначения
→ `404 TEST_ASSIGNMENT_NOT_FOUND`; реестр админа получил query `include_deleted`
(default `false`, как у `test-templates`) — по умолчанию тоже скрывает, `true`
показывает всё для разбора удалённого теста; `GET .../test-templates/{id}/assignments`
(шаблон выбран явно) фильтр не применяет. `restore_template` возвращает назначения в
оба реестра без отдельной логики. `POST .../attempts` сохранил гвард
`400 TEST_TEMPLATE_DELETED` как страховку от гонки (теперь недостижим через список,
но остаётся). Миграций нет. Подробности —
`docs/tasks/test_assignment_unassign/backend.md`.

Обновление 2026-09-02 (`optional_schedule_start`): семантика
`organization_settings.require_schedule=false` применяется и к явно переданному
`work_schedule_id`. После обязательных проверок существования, принадлежности организации и
доступности сотруднику/точке закрытый по времени график отбрасывается, смена создаётся без
графика (`work_schedule_id`, `schedule_name`, `scheduled_start_at`, `scheduled_end_at = null`).
При `require_schedule=true` сохраняется `422 SCHEDULE_WINDOW_CLOSED`; стартуемый явный график
по-прежнему привязывается. Fallback выполняется внутри `_resolve_org_shift_schedule`, поэтому
одинаков для обычного и geo-fallback старта, и пишет info-событие
`optional_schedule_fallback` с `org_id`, `work_schedule_id` и причиной
`window_closed_optional_schedule`. Модель данных и API-контракт не менялись, миграции нет.

Предыдущее обновление: 2026-08-16 (schedule_window_enforcement — запрет старта смены вне
окна графика): фикс бага с прода (график 21:48–21:52, старт в 21:53 создавал смену с
плановым окном на завтра и висел активной ~сутки) — `_resolve_org_shift_schedule` (R3,
`work_schedules`) проверял только **наличие** графика, не **время**. Новое правило S1
(`services/work_schedule.is_schedule_startable`, единственный источник истины): график
«стартуем сейчас», если `now >= next_start_at - early_start_minutes`; верхняя граница
(`now <= next_end_at`) гарантирована построением R2. `organization_settings` получил
`early_start_minutes INT NOT NULL DEFAULT 0` (0–240) — допуск на ранний старт, настройка
организации. `_resolve_org_shift_schedule` (S2) теперь считает окно+допуск для каждого
доступного графика один раз от `started_at` и фильтрует по стартуемости: явный
`work_schedule_id` вне окна → `422 SCHEDULE_WINDOW_CLOSED` (не `SCHEDULE_NOT_AVAILABLE` —
график доступен сотруднику, просто сейчас не действует); автоподбор без явного id —
`require_schedule=true` и стартуемых нет → `SCHEDULE_WINDOW_CLOSED`, стартуемый ровно
один → выбирается он, больше одного → `SCHEDULE_REQUIRED` (как раньше, но выбор сузился
до стартуемых); `require_schedule=false` и стартуемый не ровно один → смена стартует
**без графика** (`scheduled_*` = null) — изменение поведения: раньше единственный
эффективный график подставлялся всегда, в т.ч. окном на сутки вперёд, теперь вне окна
графика не даётся вовсе. `GET .../my-schedules` (S3) получил `can_start_now` (S1 на
момент ответа, на каждый item) и `early_start_minutes` (дублирует настройку — мобилка
пересчитывает `can_start_now` локально по таймеру); сортировка `items`: `can_start_now`
desc → `is_current` desc → `abs(starts_in_minutes)` asc. `PATCH .../settings` принимает
`early_start_minutes` (`ge=0, le=240`). Затронуты только старт смены и `my-schedules`:
возобновление после паузы, завершение, ручной ввод (`manual_time_entry`) и смена графика
администратором (R7) правило не проверяют — админ вправе оформить смену вне окна задним
числом. Миграция `65aa0f57410e`. Подробности — `docs/tasks/schedule_window_enforcement/backend.md`.

Предыдущее обновление: 2026-08-16 (unified_soft_delete — единый мягкий delete вместо
is_archived/is_deleted-зоопарка): `checklist_templates`/`test_templates.is_archived`
переименован в `is_deleted` (+ добавлены nullable `deleted_at`/`deleted_by_user_id`
FK→`users.id` ON DELETE SET NULL, индексы `ix_*_is_archived` переименованы в
`ix_*_is_deleted`) — теперь та же схема, что уже была у `shifts`/`penalties`/
`payroll_adjustments` (эталон, к которому конвергируем). `work_schedules.is_archived`
переименован в `is_paused` — это не удаление, а временное выключение (график
остаётся в списке, включается обратно), поле в схемах API переименовано вслед за
колонкой (ADR-003). `organization_penalty_templates`/`organizations` получили
`deleted_at`/`deleted_by_user_id` (поле `is_deleted` уже было). Новые эндпоинты:
`POST .../checklist-templates/{id}/restore`; `test-templates` получил
`DELETE .../{id}` + `POST .../{id}/restore` вместо `PATCH .../{id}/archive`
(упразднён); `POST .../penalty-templates/{id}/restore`, `POST .../penalties/{id}/restore`,
`POST .../adjustments/{id}/restore` (раньше снятый штраф/отменённое начисление
нельзя было вернуть). Query-параметры унифицированы: `include_archived` →
`include_deleted` (checklist-templates), `archived: bool | None` → `include_deleted: bool`
(test-templates, семантика упрощена до двух состояний), `include_archived` →
`include_paused` (work-schedules); `penalties`/`penalty-templates`/`adjustments`
получили новый `include_deleted`. Код ошибки `TEST_TEMPLATE_ARCHIVED` переименован
в `TEST_TEMPLATE_DELETED` (то же значение сохранено для мобильных билдов —
поле не в контракте, который они читают). Новые коды `409 *_NOT_DELETED`
(`TEMPLATE_NOT_DELETED`, `TEST_TEMPLATE_NOT_DELETED`, `PENALTY_TEMPLATE_NOT_DELETED`,
`PENALTY_NOT_DELETED`, `ADJUSTMENT_NOT_DELETED`) — восстановление уже-неудалённой
записи. Новый `AuditAction.adjustment_restore`. Обратная совместимость: мобилка
`is_archived` нигде не читает (проверено), поэтому переименование без периода
двойной выдачи; единственное читаемое мобилкой поле `is_deleted` — у организации —
не менялось. Одна ревизия Alembic `8e42f2b643ea`. Подробности —
`docs/tasks/unified_soft_delete/backend.md`.

Предыдущее обновление: 2026-08-16 (shift_self_detail — деталь своей смены по id): новый `GET /shifts/{shift_id}` — отдаёт СВОЮ смену (персональную `organization_id=null` или организационную, где пользователь — её владелец, `shift.user_id == user.id`) по id в персональном контексте `ShiftResponse` (как в `GET /shifts`: `user_name`/`user_email`/`role`/`custom_role_name`/`checklists_summary`/`created_by_name`/`edited_by_name` — `null`; `is_manual`/`is_edited`/`manual_note`/`edited_at` видны, как и везде в персональном контексте, R7). Чужая, несуществующая или soft-deleted смена — `404 SHIFT_NOT_FOUND` (существование чужих смен не раскрывается), симметрично `get_org_shift_detail`. Маршрут объявлен в роутере ПОСЛЕ статических `GET /shifts/stats` и `POST /shifts/start` — иначе FastAPI отдал бы `/shifts/stats` новому обработчику и тот упал бы на парсинге UUID. Новый сервисный метод `services/shift.get_own_shift_detail` — тонкая обёртка над уже существующей `_get_shift_with_pauses` (переиспользуется одиночными эндпоинтами жизненного цикла смены start/pause/resume/finish). Закрывает техдолг после `manual_time_entry`: мобилка избавляется от костыля поиска смены по точному совпадению `started_at` при переходах из уведомления `shift_manual_changed` и «Моих начислений». Схема `ShiftResponse` не менялась, миграций нет. Подробности — `docs/tasks/shift_self_detail/backend.md`.

Предыдущее обновление: 2026-08-15 (manual_time_entry — ручной учёт времени и начисления): `shifts` получил 6 nullable-колонок ручного ввода (`created_by_user_id`/`edited_by_user_id`/`edited_at`/`manual_note`/`deleted_by_user_id`/`deleted_at`, все FK→`users.id` ON DELETE SET NULL) — существующая заготовка `is_deleted` наконец используется; новая таблица `payroll_adjustments` (знаковые ручные начисления/удержания, `amount_minor != 0` — CHECK на уровне БД). Новые эндпоинты: `POST/PATCH/DELETE /organizations/{id}/shifts[/{id}]` + `POST .../shifts/{id}/restore` (ручные смены — создание задним числом/правка/soft-delete/восстановление, только owner/admin — **super_admin намеренно НЕ допущен**, единственная фича с явным исключением сквозного платформенного доступа, `services/common.ensure_admin_or_owner(..., allow_super_admin=False)`), `POST/GET/PATCH/DELETE /organizations/{id}/adjustments[/{id}]` + `GET .../my-adjustments`. `ShiftResponse` получил 7 additive-полей (`is_manual`/`is_edited`/`manual_note`/`edited_at`/`edited_by_name`/`created_by_name`/`is_deleted`) — первые пять видны и в персональном, и в орг-контексте (прозрачность для сотрудника), `*_by_name` — только орг-контекст. `GET .../shifts` получил `include_deleted`/`only_manual`. Payroll — additive `adjustment_amount_minor`/`adjustments_count`, `net = gross − penalty + adjustment`, query `include_adjustments` (default true), колонка в XLSX. Новые `NotificationType` (`shift_manual_changed`/`payroll_adjustment_changed`) и `AuditAction` (`shift.manual_create`/`shift.manual_update`/`shift.delete`/`shift.restore`/`adjustment.create`/`adjustment.update`/`adjustment.delete`) + `AuditResource.adjustment`. Миграция `c6d7e8f90013`. Побочный фикс: `Shift.user`/`User.shifts` relationship потребовал явный `foreign_keys` — с тремя новыми FK на `users.id` у `shifts` стало 4 пути FK к `users` (тот же паттерн, что `Organization.owner`/`owned_organizations` из admin_created_accounts). Подробности — секция «Ручной учёт времени и начисления» ниже.

Предыдущее обновление: 2026-08-12 (admin_created_accounts — учётки, создаваемые админом организации, вход по логину или email): `users.email` стал **nullable**, новые `users.login VARCHAR(32) NULL` (уникален глобально по платформе, регистронезависимо — частичный функциональный индекс `uq_users_login_lower` на `lower(login) WHERE login IS NOT NULL`) и `users.created_by_org_id UUID NULL FK→organizations ON DELETE SET NULL, indexed` — ключевое поле прав на пароль/логин учётки; `CHECK ck_users_email_or_login (email IS NOT NULL OR login IS NOT NULL)`. Новый сервис `services/member_account.py` (`create_member`/`reset_password`/`update_member_login`) — владелец/admin заводит сотрудника целиком со своей стороны (имя + опц. login/email — хотя бы одно обязательно + пароль генерируется или задаётся), сбрасывает пароль и меняет логин **только** учёткам, которые завела ЭТА организация (`created_by_org_id == org_id`), иначе `403 PASSWORD_RESET_NOT_ALLOWED`; открытый пароль возвращается один раз в ответе, никогда не логируется и не пишется в аудит. `POST /organizations/{id}/members` (создать), `POST /organizations/{id}/members/{user_id}/reset-password` (сбросить пароль — отзывает все refresh-токены + сбрасывает lockout), `PATCH /organizations/{id}/members/{user_id}` расширен полем `login` (partial: непереданные ключи не трогаются). `POST /auth/login` принимает **или** `login`, **или** `email` (ровно одно; старые мобильные билды шлют только `email` — работает без изменений); поиск — сперва `lower(login)`, затем `lower(email)`; `services/lockout.py` считает неудачи по нормализованному идентификатору вместо email. `MemberResponse` дополнен `user_login`/`password_managed` (аддитивно); `user_email` везде, где раньше был не-nullable `str`, остаётся строкой — `""` вместо `null` при отсутствии email (обратная совместимость мобильных билдов); `UserResponse`/`AdminUserResponse`/`AdminUserDetailResponse` получили `login`, у `UserResponse.email` тип стал `EmailStr | None`. Новые `AuditAction`: `member.create`, `member.password_reset`, `member.login_update`. Миграция `b4c5d6e70012`. Подробности — `docs/tasks/admin_created_accounts/backend.md`.

Предыдущее обновление: 2026-07-24 (employee_tests + notifications — тестирование сотрудников и внутриапповый центр уведомлений): новая таблица `notifications` (pull-модель без OS-push, получатель `User`, `type` без CHECK — новые типы не требуют миграции; единственный текущий producer — employee_tests); 7 новых таблиц employee_tests — `test_templates`→`test_questions`→`test_question_options`, `test_assignments` (денорм статуса, upsert по `UNIQUE(template_id,member_id)`), `test_attempts`+`test_attempt_questions`+`test_attempt_options` (снимок как у чек-листов); грейдинг all-or-nothing, `pass_threshold_percent` снимается в попытку на старте (ADR-003 — колонка сверх исходной таблицы backend.md, введена по текстовому требованию того же документа); `TestAssignmentOut.last_attempt_id` (additive nullable) — id последней сданной попытки, нужен админке для перехода в разбор `GET .../test-attempts/{id}` из реестра (контракт-фикс аналитика после ревью admin-трека). Миграции `6686fd74797c`→`9632b96364fd`. Подробности — секции «Центр уведомлений»/«Тестирование сотрудников» ниже.

Предыдущее обновление: 2026-07-22 (work_schedules — графики работы, авто-финиш по графику, переработки, план/факт в зарплате): `organizations.timezone` (IANA, default `Europe/Moscow`, валидация через `zoneinfo`); новые таблицы `work_schedules`+`work_schedule_roles`/`work_schedule_locations`/`work_schedule_member_overrides` (калька модели чек-листов, но график без единой привязки действует на ВСЕХ — отличие от чек-листов); `shifts` получил снимок графика (`work_schedule_id`/`schedule_name`/`scheduled_start_at`/`scheduled_end_at`) и `finish_reason` (manual/auto_schedule); новая таблица `shift_overtime_requests` (заявки на переработку, частичный уникальный индекс — максимум одна pending/approved заявка на смену); `organization_settings.auto_finish_hours` удалён, заменён на `auto_finish_by_schedule`/`require_schedule`/`late_tolerance_minutes`/`overtime_request_days`; авто-завершение смен теперь идёт строго по плановому концу графика (Celery раз в 60с), персональные смены больше не авто-завершаются вообще; payroll получил план/факт (`planned_seconds`/`planned_amount_minor`/`delta_amount_minor`) и опоздания (`late_count`/`late_seconds_total`). Миграция `f2a3b4c5d6e7`. Подробности — секция «Графики работы» ниже.

Предыдущее обновление: 2026-07-22 (member_display_name — имя участника внутри организации: `organization_members.display_name` VARCHAR(100) NULL, `PATCH /organizations/{id}/members/{user_id}` (owner/admin/super_admin, employee — 403) для установки/сброса, additive nullable `display_name` рядом с `user_name` в `MemberResponse`/`ShiftResponse`/`OrgChecklistInstanceResponse`/`PenaltyResponse`/`PayrollItemResponse`/`EmployeeStatsResponse`, аудит `member.display_name_update`)

Последнее обновление (checklist_reports): управленческие отчёты по чек-листам — query-параметр `checklists` (`none`/`all_completed`/`has_incomplete`/`required_incomplete`) в `GET /organizations/{id}/shifts`, additive nullable `checklists_summary` в `ShiftResponse` (только орг-эндпоинты списка/детали смены), новый реестр `GET /organizations/{id}/checklist-instances` с фильтрами/сортировкой/пагинацией; индексы `ix_checklist_instances_template_id` и составной `ix_checklist_instances_shift_id_status`

---

## Профили доступа (`access_profiles`)

ТЗ `../docs/tasks/access_profiles/backend.md`, ADR-006 корня (`../docs/decisions/006-access-profiles.md`). Профиль доступа — именованный набор прав по разделам веб-кабинета, выдаётся участнику с системной ролью `employee`. Системные роли, ADR-001 (owner ≠ member) и ADR-002 не меняются; кастомная «Роль» (`organization_roles`) прав не несёт.

**Каталог** — `src/app/core/access_catalog.py`, единый источник правды: `ACCESS_SECTIONS` (код, группа, уровни, русское название для сообщений), порядок записей = порядок конструктора на клиенте. Уровни `view` / `manage`, `manage` покрывает `view`; `checklist_instances`, `stats`, `audit` — только `view`. Отдаётся клиентам через `GET /api/v1/access-permissions` (authenticated). Новый раздел кабинета = одна запись в каталоге + `ensure_permission` в сервисе.

**Модель.** `OrganizationAccessProfile` (`organization_access_profiles`): `name` (уникально без регистра среди живых — частичный индекс `uq_organization_access_profiles_org_name`), `description`, `permissions` JSONB `{section: level}` (валидация только Pydantic по каталогу — неизвестный раздел / недопустимый уровень / пустой объект → 422; CHECK в БД нет), soft-delete `is_deleted/deleted_at/deleted_by_user_id`. `OrganizationMember.access_profile_id` — инвариант «не NULL только у `employee`» держит сервис: `update_member_role` обнуляет профиль при повышении до `admin`, выдача участнику-admin → `409 ACCESS_PROFILE_REQUIRES_EMPLOYEE`.

**Эффективные права** (вычисляются на каждый запрос, не хранятся, JWT не меняется) — `services/common.py`:
- `effective_from_member(org, user_id, member, *, is_super_admin)` — единственное место вычисления прав над уже загруженным членством: owner / member `admin` / `super_admin` → `full_permissions()`; `employee` с живым профилем → `profile.permissions`; иначе `{}`. Используется и guard'ом, и `batch_get_my_roles` (`my_permissions`).
- `ensure_permission(session, org, user_id, section, level, *, allow_super_admin=True) -> bool` — один SELECT членства с `joinedload` профиля (запрос роли super_admin — только если ни роль, ни профиль не дали доступ); возвращает «вызывающий — полный админ» для правил эскалации без повторного запроса. Полный админ проходит сразу (super_admin — только при `allow_super_admin=True`), `employee` — если уровень профиля покрывает требуемый; иначе `AccessError 403 FORBIDDEN` с сообщением `Недостаточно прав: требуется «<раздел>» — <просмотр|управление>`. Порядок ADR-004: guard (403) до `require_active_subscription` (402).
- `has_permission` — булева форма (видимость `current_rate`, доступ к чек-листам смены), `profile_permissions(member)` — права загруженного профиля, `ensure_can_manage_member(target, actor_is_full_admin=...)` — защита от эскалации (п.6/6a): над участником-`admin` и над любым участником с профилем доступа (даже таким же) действует только полный админ.
- `ensure_admin_or_owner` остаётся только для операций «полного администратора»: биллинг/подписка, смена системной роли, управление профилями и их выдача. Удаление организации — `ensure_owner`. Локальные `_check_admin_or_owner` (`organization_role`, `checklist_template`, `work_schedule`, `work_location`, `organization_settings`) удалены.

**Классификация guard'ов.** Чтение → `view`, создание/изменение/удаление/восстановление/рассмотрение → `manage`:
`shifts` — `GET /organizations/{id}/shifts[/{shift_id}]`, гео-фото смены (`file_storage`), ручные смены/правки/удаление/восстановление (`manual_shift`, `allow_super_admin=False`); `overtime` — реестр/рассмотрение; `schedules` — все `work_schedule` (кроме `/my-schedules`), включая `members/{uid}/schedules`, overrides, смену графика у смены; `members` — `POST/PATCH/DELETE /members`, `reset-password`, `custom-role` (+ `ensure_can_manage_member`; `members:view` читает список профилей); `roles` — create/update/delete ролей; `checklist_instances` — реестр, чтение чек-листов чужой смены (`_check_shift_access`, super_admin по-прежнему не допускается), фото чек-листов; `checklist_templates` — шаблоны/пункты/назначения/точки/графики/overrides, effective-чек-листы другого участника; `tests` — шаблоны, валидация (`manage`), назначения, попытки; `payroll` — отчёт/экспорт/ставки (`view`), запись ставок, начисления и категории (`manage`; начисления и категории — `allow_super_admin=False`, их список — `payroll:view`); `penalties`; `stats`; `knowledge` — мутации узлов, reorder, `GET/PUT .../access`, загрузка и удаление файлов `knowledge_base` (обладатель `knowledge:manage` в `_resolve_viewer` — «manager», видит всё дерево); `work_locations` — create/update/delete (список — member-level); `invites` — `rotate-invite`; `settings` — `GET/PATCH /settings`, `PATCH /organizations/{id}`; `audit` — `GET /audit-logs`. Member-level доступы (`ensure_member`) не сужались.

**Эскалация.** Обладатель `members:manage` создаёт только `employee` без профиля (`role=admin` или `access_profile_id` → 403); правка логина/имени, сброс пароля, удаление и кастомная роль — только для `employee` без профиля (админ или участник с любым профилем → 403, правило 6a: иначе сброс пароля сотруднику с более широким профилем даёт вход под ним); системные роли не меняет. `DELETE /members/{uid}` — `allow_super_admin=False`, как до фичи. Профиль нельзя выдать/снять себе (403, кроме super_admin).

**API** (`api/v1/access_profiles.py`, сервис `services/access_profile.py`, ошибки `AccessProfileError`): `GET/POST /organizations/{id}/access-profiles`, `GET/PATCH/DELETE .../{profile_id}`, `POST .../{profile_id}/restore`; `PATCH /organizations/{id}/members/{uid}/access-profile` (в `api/v1/organizations.py`). Чтение — `members:view` (полный админ проходит guard сразу), остальное — полный админ + `require_active_subscription`. `members_count` — одним `GROUP BY`. Удаление — soft-delete + явная отвязка участников в той же транзакции (`detached_members` в ответе), restore участников не возвращает. Коды: `ACCESS_PROFILE_NOT_FOUND` (404), `ACCESS_PROFILE_NAME_TAKEN` (409, в т.ч. гонка по индексу), `ACCESS_PROFILE_NOT_DELETED` (409), `ACCESS_PROFILE_REQUIRES_EMPLOYEE` (409).

**Расширение контрактов (аддитивно).** `MemberResponse.access_profile: {id,name}|null` (у admin всегда null); `MemberCreateRequest.access_profile_id`; `OrganizationResponse.my_permissions` / `my_access_profile` — считаются в `batch_get_my_roles` (теперь возвращает `MyOrgAccess`; профиль и кастомная роль — `selectinload`, без N+1; super_admin определяется по `user.role` без запроса). `GET /organizations/{id}` закрыт `ensure_member` (раньше любой аутентифицированный получал `invite_code` по UUID); блок `subscription` заполняется любому с непустыми `my_permissions` (полный админ и обладатель профиля — режим «только чтение» подписки в админке). `my_access_profile` — null, если права полные (super_admin, сам состоящий employee с профилем). `current_rate` в списке участников и `PATCH .../members/{uid}` — полному админу или `payroll:view`.

**Аудит.** `access_profile.create|update|delete|restore` (resource `access_profile`; update — `changed_fields` и новый `permissions`, delete — `detached_members`), `member.access_profile_update` (`user_id`, `access_profile_id`, `access_profile_name`), `access_profile_id` в summary `member.create`.

**Тесты** — `tests/test_access_profiles.py`: CRUD и валидация, выдача, матрица «view читает / 403 на мутацию; manage мутирует; без раздела — 403» для каждого раздела каталога (тест сверяет покрытие матрицы с `ACCESS_SECTIONS`), эскалация, `my_permissions`, закрытие `GET /organizations/{id}`, исключения `allow_super_admin=False`, аудит.

## Уведомления по чек-листам (`checklist_notifications`)

ТЗ `../docs/tasks/checklist_notifications/backend.md`. Модели —
`models/checklist_notification.py`, логика — `services/checklist_notification.py`,
CRUD правил — `services/checklist_template.py`, Beat — `tasks/checklist_notifications.py`.

**Правила шаблона** (`checklist_notification_rules`). До 5 на шаблон (лимит в
сервисе, `422 CHECKLIST_NOTIFICATION_RULES_LIMIT`), CHECK `offset_minutes BETWEEN 1
AND 1440`, UNIQUE `(template_id, anchor, offset_minutes, recipient)` —
**DEFERRABLE INITIALLY DEFERRED**: PATCH обновляет правила на месте по `id`, и обмен
значениями двух правил в одном запросе при немедленной проверке упал бы на
промежуточном состоянии. Дубли во входном списке (тот же ключ или тот же `id`
дважды) отсекает сервис (`422 CHECKLIST_NOTIFICATION_RULE_DUPLICATE`), `id` не этого
шаблона — `404 CHECKLIST_NOTIFICATION_RULE_NOT_FOUND`; порядок проверок: лимит →
дубль → принадлежность `id`. Отказ по правилам не оставляет частично применённый
PATCH: правила обрабатываются до правки полей шаблона, `POST` с `id` в правилах
отбивается до вставки шаблона. Конкурентные PATCH одного шаблона сериализуются
`SELECT ... FOR UPDATE` строки шаблона. Правка правил обновляет `updated_at` шаблона.
Права — как у остальных операций шаблона (`checklist_templates` view/manage,
запись — с проверкой подписки). В ответах шаблона (`POST`/`PATCH`/`restore`/деталь/
элемент списка) — `notification_rules: [{id, anchor, offset_minutes, recipient,
position}]` по `position`.

**R1 — планирование** (`schedule_jobs_for_instances`, вызывается в конце
`create_instances_for_shift`, только орг-смены). Для каждого созданного `pending`-
экземпляра с шаблоном — задание на каждое правило шаблона (снимок `recipient`/
`anchor`/`offset_minutes`). `compute_due_at`: `after_start` — от
`max(scheduled_start_at, started_at)` при графике, иначе от `started_at`;
`before_end` — `scheduled_end_at − offset` только при графике и только если срок
позже `started_at`. Экземпляр сразу `completed` — заданий нет. Изменения правил на
созданные задания не влияют; удаление правила обнуляет `rule_id` (FK `ON DELETE SET
NULL`).

**R2 — отправка** (`dispatch_due_jobs` + Beat `dispatch_checklist_notifications`,
60 с). Пачка ≤64 `pending`-заданий с `due_at <= now` (частичный индекс
`ix_checklist_notification_jobs_pending_due_at`) под `FOR UPDATE SKIP LOCKED`,
одна пачка — одна транзакция (уведомления + статус задания), до 50 пачек за
запуск — 3200 заданий за тик, очередь после часов простоя разбирается за несколько
тиков. Пачка 64, а не больше: каждое задание — свой SAVEPOINT, а свыше 64
подтранзакций в транзакции PostgreSQL переполняет кэш subxid в снапшотах
(suboverflow — замедление чтения во всех сессиях). Причины пропуска по порядку: `rule_deleted` (`rule_id IS NULL`) →
`completed` → `shift_finished` (смена `finished`, в т.ч. в окне дозаполнения, или
`is_deleted`) → `org_inactive` (организация удалена или эффективный статус
подписки в `READ_ONLY_STATUSES`; нет строки подписки — активна, как
`require_active_subscription`) → `not_member` (только `recipient=employee`:
пользователь смены больше не участник организации — членство удалено; эскалация
руководителям по такой смене уходит) → отправка: `employee` → `checklist_reminder`
пользователю смены, `managers` → `checklist_overdue` каждому руководителю, нет
руководителей → `no_recipients`. Обработанное задание получает `processed_at` и
больше в выборку не попадает. **Изоляция сбоев:** каждое задание пачки — свой
SAVEPOINT (`begin_nested`); исключение откатывает только его уведомления, задание
помечается `skipped` с `skip_reason='error'` (вторым SAVEPOINT) и пишется
`checklist_notification_job_failed` (structlog: `job_id`, `organization_id`, тип и
место исключения — без текста сообщения, в нём бывают персональные данные). Если
не удалась и пометка — задание остаётся `pending` и повторится следующим тиком, но
остальные задания пачки всё равно отрабатываются. Контекст пачки (организации, подписки, имена, точки,
руководители по организации) грузится пакетно (`_Lookup`).

**R3 — закрытие смены** (`notify_shift_checklists_incomplete`). Оба пути
финализации — async `finalize_shift_checklists` (ручное завершение и inline
авто-финиш при `checklist_grace_minutes = 0`) и sync `_finalize_shift_checklists_sync`
(Celery авто-финиш при `grace = 0` и `finalize_expired_checklist_grace_periods`) —
делают `UPDATE ... RETURNING` и передают только экземпляры, переведённые в
`incomplete` этим вызовом: переход однократный, повторная финализация ничего не
возвращает и дубля не шлёт. Одно `checklist_incomplete` на смену каждому
руководителю со списком названий (по `created_at`). Условия: `checklist_incomplete_
notify` (нет строки настроек — `true`) и активная организация. Момент закрытия для
текста передаётся явно (`finished_at`), потому что финализация идёт до записи
`shift.finished_at`. **Изоляция:** все пути вызывают R3 через
`notify_shift_checklists_incomplete_safely` — свой SAVEPOINT и `except Exception` с
логом `checklist_incomplete_notify_failed` (`shift_id`, `organization_id`, тип и
место исключения, без текста). Сбой теряет только уведомление: `finish_shift` не
отдаёт 500, а Beat-авто-финиш и финализация окна дозаполнения не откатываются для
остальных смен своей транзакции. Async-путь вызывает обёртку через `run_sync`.

**R4 — руководители** (`manager_user_ids`): owner + участники `admin` + `employee` с
живым профилем, где `checklist_instances` не ниже `view` (`profile_permissions` +
`level_covers` — та же логика, что `has_permission`, без `super_admin`). Пользователь
смены исключается, даже если сам руководитель. **Одна реализация на оба режима:**
R2–R4 написаны на sync `Session`; async-путь вызывает их через
`AsyncSession.run_sync` в той же транзакции. Тесты гоняют ту же sync-логику через
`run_sync` на SAVEPOINT-сессии, Celery-обёртки — в `tests/test_tasks.py`.

**Тексты** (`organizations.timezone`, `HH:MM`, `DD.MM HH:MM` если дата момента по
местному времени не сегодняшняя): время смены — **фактический** `started_at` (и
`finished_at` для R3), имя — `display_name`, иначе `users.name`; точка — только если
есть у смены. `title` обрезается до 255 символов (колонка `VARCHAR(255)`).
Payload: `organization_id`, `shift_id`, `checklist_instance_ids`, `template_ids`
(без `null` у экземпляров без шаблона), `employee_user_id`, `employee_member_id`
(`null`, если членства уже нет).

**Лента.** `NotificationOut` (элемент `GET /notifications` и ответ
`POST /notifications/{id}/read`) отдаёт `organization_id` верхнего уровня — колонка
была и раньше, поле только добавлено. Админке оно нужно для метки организации и
переключения при переходе: у `shift_manual_changed`/`payroll_adjustment_changed`/
`penalty_changed` организации в `payload` нет. Мобилка читает поле у
`penalty_changed` — открывает «Мои штрафы» нужной организации (сотрудник бывает в
нескольких); у остальных типов игнорирует.

**Миграция `e1f2a3b4c5d6`** начинается с `SET LOCAL lock_timeout = '5s'`: при занятых
`checklist_templates`/`checklist_instances`/`organizations`/`organization_settings`
она падает через 5 с, а не выстраивает очередь запросов за своей блокировкой.

**Известные ограничения.**
- Правка `started_at` открытой смены админом не пересчитывает `due_at` уже
  созданных заданий: срок считается один раз, на старте смены.
- Ретенции для `checklist_notification_jobs` пока нет — обработанные задания
  копятся; удаляются только каскадом вместе с экземпляром или организацией.
- R3 в Beat-задачах авто-финиша и финализации окна — SAVEPOINT на каждую смену в
  одной транзакции задачи. Если за тик закрывается больше 64 смен с невыполненными
  чек-листами, транзакция на время прогона уходит в suboverflow. Это
  кратковременная деградация чтения, не ошибка. Решается нарезкой этих задач на
  пачки, если упрёмся.

## Push через FCM (`web_push`)

ТЗ `../docs/tasks/web_push/backend.md`. Модели — `models/push_device.py`, колонки
`Notification.push_status`/`push_processed_at`; Firebase — `core/firebase.py`
(единственное место, где трогается `firebase_admin`); отправка — `services/push.py`
(sync, Celery); устройства — `services/push_device.py` (async); задачи —
`tasks/push.py`; API — `api/v1/push.py`.

**Устройства** (`push_devices`). Один FCM registration token (`getToken` клиента) —
одна строка. Уникальность — индекс `uq_push_devices_token_md5` по `md5(token)`:
токен допускается до 4096 символов, а строка btree-индекса ограничена ~2700 байтами;
поиск по токену — `md5(token) = md5(:t) AND token = :t`. `POST /push/devices` —
`INSERT ... ON CONFLICT (md5(token)) DO UPDATE`: тот же пользователь — идемпотентно
(тот же `id`, всегда `201`), другой пользователь — устройство переходит к текущему
(вход под другим аккаунтом в том же браузере), `last_success_at` сбрасывается;
`failure_count = 0` при любой регистрации. Свыше 10 устройств удаляются с самым
старым `last_seen_at`; регистрации одного пользователя сериализуются
`pg_advisory_xact_lock`. Токен — секрет-подобные данные: в логах только
`device_id`, в ответах API токена нет.

**P1 — когда.** Без связи с кодом создания уведомлений: новая строка
`notifications` получает `push_status='pending'` значением по умолчанию колонки
(ORM-дефолт и `server_default`), Beat `dispatch_push_notifications` раз в 10 с
выбирает закоммиченные `pending` по частичному индексу
`ix_notifications_push_pending (created_at) WHERE push_status = 'pending'`.
Откаченная транзакция строку не оставляет — push нет. Async-эндпоинты и sync
Beat-задачи ничего не вызывают и не замедляются; задержка до отправки — ~10–20 с.
Тик с `expires=30`: занятый воркер не выполняет накопившиеся тики подряд.
Одновременно идёт не больше одного разбора: тик берёт
`pg_try_advisory_xact_lock(hashtextextended('dispatch_push_notifications', 0))` на
отдельном соединении и, если блокировку держит другой разбор, сразу выходит (лог
`push_dispatch_already_running`). Медленный FCM не копит параллельные разборы, которые
заняли бы все слоты `celery worker -B` и задержали бы остальные Beat-задачи. Повтор
`retry_push_delivery` берёт ту же блокировку; занята — тот же повтор переносится на
15 с (`RETRY_BUSY_COUNTDOWN`) без траты попытки (`info push_retry_deferred`): push
занимает не больше одного слота. Задача получает `deadline` (`created_at` + 6 ч) и после
него выходит без переноса (`info push_retry_expired`).

**P2 — один раз.** Пачка ≤64 под `FOR UPDATE SKIP LOCKED`. Подготовка сообщений —
чистый Python, без SAVEPOINT: сбой одного уведомления помечает его `skipped` (лог
`push_notification_failed`, без текста исключения), остальные идут дальше; статусы
`sent`/`skipped` пишутся двумя UPDATE на пачку.
Транзакция захвата **коммитится до сети**: строки уведомлений не держатся
заблокированными на время HTTP к FCM (иначе `POST /notifications/{id}/read` ждал бы
таймаута FCM). Следствие — «не больше одного раза»: сбой воркера между захватом и
отправкой теряет push, а не дублирует его. До 50 пачек за тик. Повтор
`retry_push_delivery` — с `acks_late=False` (глобально `True`): задача
подтверждается до выполнения, и упавший после отправки воркер не отправит push
второй раз.

**P3/P4 — пропуски.** `skipped` без отправки: уведомление старше 6 ч на момент
обработки, push выключен (нет или невалидны учётные данные), у получателя нет
устройств. Строки с `push_status IS NULL` (до фичи) не выбираются никогда. Без
учётных данных: `GET /push/config` → `enabled: false`, при старте api (lifespan) и
worker (`worker_init`) один раз warning `push_disabled` (`reason`:
`credentials_missing`/`credentials_invalid`); невалидные данные не роняют старт.

**P5/P6 — сообщение.** `messaging.Message(token=…, data=…, webpush=WebpushConfig(
headers={"TTL": "21600", "Urgency": "high"}))`, без блока `notification`. `data`
(все значения — строки): `notification_id`, `type`, `title`, `body` (`""` при
`null`), `organization_id` (`""` при `null`), `payload` (JSON-строка, `{}` при
`null`), `tag`, `created_at` (ISO-8601, `Z`). `tag`: `checklist_*`/`shift_*` с
`payload.shift_id` — `<type>:<shift_id>`, остальные — `<type>:<notification_id>`.
Бюджет JSON `data` — 3584 байта (лимит FCM 4096 минус обёртка FCM для web push и
шифрование): не помещается — `payload` → `{}`, затем укорачивается `body`
(в крайнем случае `title`) с многоточием. `Message.token` в firebase-admin 7.8
помечен устаревшим в пользу `fid`; FID-регистрация вне scope, его `DeprecationWarning`
фильтр Python по умолчанию не выводит, в pytest он отфильтрован в `pyproject.toml`.

**P7 — ответы FCM** (`classify`). Перед отправкой один `SELECT id, user_id` по
устройствам пачки (`drop_moved_devices`): устройство, которое после захвата удалено
или перешло к другому пользователю, отбрасывается. Перед каждой пачкой
`firebase.ensure_access_token()` обновляет OAuth-токен, если он истёк или истекает
в ближайшие ~4 мин (таймаут 10 с): сбой OAuth случается до первого сообщения, а не
в одном из потоков `send_each` после того, как часть пачки ушла. `send_each`
пачками до 10 сообщений из целых уведомлений вне транзакции (SDK шлёт пулом
потоков, поток на сообщение; HTTP 500/503 сам повторяет до 4 раз), таймаут HTTP
10 с (`httpTimeout`). Затем короткая транзакция по устройствам. Исход по
устройству за прогон:
- `UNREGISTERED`, `SENDER_ID_MISMATCH`, `INVALID_ARGUMENT` с нарушением поля
  `message.token` (или текстом «registration token») — устройство удаляется;
- успех — `last_success_at`, `failure_count = 0`;
- HTTP-ответ FCM `QUOTA_EXCEEDED`/`RESOURCE_EXHAUSTED` (429), `UNAVAILABLE` (503),
  `INTERNAL` (500), прочий `UNKNOWN` с ответом, а также ошибка без HTTP-ответа,
  после которой FCM мог принять сообщение (таймаут чтения, обрыв — SDK к этому
  моменту уже повторил POST по `Retry(read=1)`; 200 с телом не-JSON), —
  `failure_count += 1` и
  `last_error_at` **один раз за прогон**, только для мониторинга; успех в том же
  прогоне побеждает. **Устройство не удаляется
  никогда:** при опросе раз в 10 с минутный сбой FCM иначе снёс бы устройства всех
  пользователей. Удаление — только по ответам о самом токене (выше) и плановой
  очисткой по `last_seen_at`. Повтор `retry_push_delivery` планируется **на каждое
  сообщение** с временной ошибкой, если устройство не удалено, — даже когда другое
  сообщение на это устройство прошло. Задержки 60/300/900/1800/1800 с: не больше 30 мин, потому
  что неподтверждённую отложенную задачу Redis-брокер переотдаёт через
  `visibility_timeout` 1 ч. Повтор, который вышел бы за 6 ч от создания
  уведомления, не планируется;
- `THIRD_PARTY_AUTH_ERROR`, прочие `UNAUTHENTICATED`/`PERMISSION_DENIED` — один
  `error` `push_auth_failed` на прогон, без повторов и без счётчика;
- прочий `INVALID_ARGUMENT` и иные ошибки — `warning` `push_send_failed`, без
  повторов;
- **сбой всей пачки** (`Outcome.network` и `SendReport.error`): OAuth-токен не
  обновился, исключение из `send_each` или у какого-то сообщения не установлено
  соединение с FCM — запрос гарантированно не ушёл. SDK отдаёт сеть по каждому
  сообщению (`requests.Timeout` → `DeadlineExceededError`, `ConnectionError` →
  `UnavailableError`, прочее → `UnknownError`, у всех `http_response = None`),
  поэтому `classify` смотрит причину: `FirebaseError.cause` → requests →
  `MaxRetryError.reason`. `network` — только `NewConnectionError`,
  `ConnectTimeoutError`, `NameResolutionError`. Проход останавливается (следующие
  пачки упали бы так же), устройства не трогаются, Celery-повторов нет.
  `release_claims` возвращает в `pending` с `push_processed_at = now` уведомления,
  ни одно сообщение которых не получило ответа FCM (`SendReport.releasable`), и
  только моложе 30 мин (`RELEASE_MAX_AGE`); старшие остаются `sent`, `warning`
  `push_release_too_old`. Уведомление с частью ответов остаётся `sent`: возврат
  продублировал бы ушедшее. `claim_pending` берёт возвращённое снова только после
  паузы: возраст уведомления на момент сбоя, от 1 до 5 мин (≈ удвоение от попытки
  к попытке; новые уведомления без `push_processed_at` идут сразу). Лог
  `push_send_batch_failed`: `error` с `series_start=true` в начале серии сбоев
  (в БД нет других возвращённых уведомлений), дальше `warning`; первая успешная
  отправка возвращённых, после которой их не осталось, — `info`
  `push_send_recovered`. В повторе `retry_push_delivery` сбой пачки планирует
  следующий повтор (`warning`), устройства не трогаются.
Повтор шлёт только на устройства, которые всё ещё принадлежат получателю: токен
мог перейти к другому пользователю.

**P8 — получатели.** Все устройства `notification.user_id`, оба `app`. Серверной
настройки «push выключен» нет: переключатель в профиле удаляет устройство
(`DELETE /push/devices/{id}`), выход — `push_token` в `POST /auth/logout` (по
refresh-токену, в том числе уже отозванному: повторный выход после сбоя сети тоже
останавливает push этого браузера; чужой или неизвестный токен — тихо).

**Известные ограничения.**
- Устройство без регистрации 60 дней удаляет `cleanup_stale_push_devices`
  (ежедневно 03:30 UTC). Клиенты регистрируются при каждом запуске, поэтому живые
  устройства не страдают; браузер, который не открывали дольше, снова
  зарегистрируется при следующем входе.
- Пока FCM недоступен целиком, возвращённые уведомления пробуются раз в 1–5 мин,
  а каждое новое — сразу по появлении: проход делает не больше одной попытки
  (`warning`). Уведомление, которое упадёт снова в возрасте старше 30 мин,
  остаётся `sent`: push теряется. Если серия закончилась так, что возвращённых не
  осталось без успешной отправки, `info` `push_send_recovered` не пишется.
- Дубль push возможен, когда FCM мог принять сообщение без ответа: SDK повторяет
  POST после таймаута чтения или обрыва, и Celery-повтор (`transient`) шлёт его
  ещё раз — до `len(RETRY_COUNTDOWNS)` раз. Если первая попытка urllib3 отправила
  запрос, а повтор не смог соединиться, итог — ошибка соединения, уведомление
  возвращается в `pending` (не старше 30 мин).
- Сетевой сбой посреди пачки теряет неотправленные сообщения уведомления, часть
  сообщений которого получила ответ (на другие устройства получателя): повтор
  продублировал бы ушедшее.
- Повторы живут в Redis-брокере: рестарт Redis без персистентности теряет
  запланированные повторы (push — дополнение к ленте, лента не теряется).
- `TTL` сообщения — фиксированные 21600 с от отправки: повтор через ~1,5 ч может
  быть доставлен до ~7,5 ч после события.

## Модели (SQLAlchemy)

| Модель | Таблица | Описание |
|--------|---------|----------|
| `User` | `users` | Пользователь (**email nullable** — учётка admin_created_accounts может не иметь почты, хранится в нижнем регистре (`services/auth.normalize_email`, oauth_unverified_link 2026-12-09), `UNIQUE` на колонке плюс уникальный частичный `uq_users_email_lower (lower(email)) WHERE email IS NOT NULL` — занятость без учёта регистра, им же обслуживается поиск по `lower(email)` (миграция `d4f7a2c9e315` заменила неуникальный `ix_users_email_lower`), name, phone, **password_hash nullable** — OAuth-only пользователь может не иметь пароля, is_verified, role: super_admin/user, **login VARCHAR(32) nullable** — вход по логину, уникален глобально без учёта регистра (частичный функциональный индекс `uq_users_login_lower`), **created_by_org_id nullable FK→organizations ON DELETE SET NULL (`use_alter=True` — цикл с `organizations.owner_id`), indexed** — заполнен только для учёток, заведённых админом организации, определяет права на пароль/логин; `owner`/`owned_organizations` (Organization↔User) требуют явный `foreign_keys` — с этой колонкой между таблицами два пути FK). `CHECK ck_users_email_or_login (email IS NOT NULL OR login IS NOT NULL)` (admin_created_accounts) |
| `RefreshToken` | `refresh_tokens` | JWT refresh-токен (token, expires_at, revoked) |
| `UserPreference` | `user_preferences` | Личная настройка пользователя (`table_column_settings`): непрозрачное JSON-значение по строковому ключу. PK `(user_id, key)` — отдельного `id` и доп. индексов нет, все чтения по `user_id` (левый префикс PK); user_id→`users` CASCADE, key VARCHAR(120), value JSONB (всегда объект), created_at, updated_at. К организации не привязана |
| `UserNotificationPreference` | `user_notification_preferences` | Личные настройки уведомлений пользователя по организации (`notification_preferences`): opt-out (нет строки = `enabled=true`, `disabled_groups=[]`), user_id→`users` CASCADE, organization_id→`organizations` CASCADE, `enabled` bool default true, `disabled_groups` JSONB default `'[]'` (нормализованный список отключённых `NotificationGroup`), created_at, updated_at. `UNIQUE(user_id, organization_id)` (`uq_user_notification_pref_user_org`), индекс `(organization_id, user_id)` (`ix_user_notification_pref_org_user`) под batch-фильтрацию получателей |
| `OAuthIdentity` | `oauth_identities` | Привязка user↔провайдер (user_id→CASCADE, provider google/apple, provider_user_id — `sub` из id-токена, email — справочно на момент привязки, created_at). `UNIQUE(provider, provider_user_id)`, `UNIQUE(user_id, provider)`, индекс `(user_id)` |
| `OAuthProviderSetting` | `oauth_provider_settings` | Платформенная настройка: какой Client ID бэк принимает как `aud` для пары provider×client_type (5 валидных комбинаций: google×{web,android,ios}, apple×{ios,web}); enabled — kill-switch, updated_by→users SET NULL, updated_at. `UNIQUE(provider, client_type)`. Редактируется только super_admin, не ENV |
| `VerificationCode` | `verification_codes` | Код верификации email (code, expires_at, **attempts** — счётчик неверных вводов; при `>= max_code_attempts` код «сжигается») |
| `Shift` | `shifts` | Рабочая смена (user_id, organization_id, **work_location_id nullable FK→work_locations ON DELETE SET NULL, indexed** — точка открытия смены, started_at, finished_at, status, has_incomplete_required_checklists, **is_deleted bool NOT NULL default false** — soft-delete смены (заготовка `fines`, задействована `manual_time_entry`); все читающие запросы по сменам фильтруют `is_deleted=false`; **work_schedule_id nullable FK→work_schedules ON DELETE SET NULL, indexed**, **schedule_name/scheduled_start_at/scheduled_end_at nullable** — снимок графика на момент старта (work_schedules), **finish_reason nullable enum** `manual`/`auto_schedule` — причина завершения; **manual_time_entry:** `created_by_user_id`/`edited_by_user_id`/`deleted_by_user_id` nullable FK→users.id ON DELETE SET NULL — кто создал/правил/удалил смену вручную (NULL у всех — смена обычного потока), `edited_at`/`deleted_at` nullable timestamptz, `manual_note` nullable VARCHAR(500) — причина последней ручной операции. `Shift.user`/`User.shifts` relationship требует явный `foreign_keys` — четыре пути FK shifts→users; **shift_geo_photo_fallback:** `geo_fallback_photo_file_id` nullable FK→`files.id` ON DELETE SET NULL — снимок с камеры, которым сотрудник подтвердил старт вместо координат, `geo_fallback_reason` nullable VARCHAR(40) (enum `GeoFallbackReason`, `native_enum=False`: `GEO_PERMISSION_DENIED`/`GEO_PERMISSION_DENIED_FOREVER`/`GEO_SERVICE_DISABLED`/`GEO_UNAVAILABLE`/`GEO_UNSUPPORTED`/`GEO_INSECURE_CONTEXT` — машинные коды клиента, имена членов = значениям). Инвариант: «стартовала без геопроверки» ⇔ `geo_fallback_reason IS NOT NULL`, поэтому признак переживает удаление фото) |
| `Pause` | `pauses` | Пауза внутри смены (shift_id, started_at, finished_at) |
| `Organization` | `organizations` | Организация (name, owner_id, invite_code, is_deleted + deleted_at/deleted_by_user_id — soft-delete, `unified_soft_delete`; восстановление вне scope, **timezone VARCHAR(64) NOT NULL default `Europe/Moscow`** — IANA-имя, валидируется через `zoneinfo` при `PATCH`, work_schedules) |
| `OrganizationMember` | `organization_members` | Участник (org_id, user_id, role, role_id → custom_role, **display_name nullable VARCHAR(100)** — имя участника внутри ЭТОЙ организации, не трогает `users.name`; уникальность не требуется, `member_display_name`) |
| `WorkSchedule` | `work_schedules` | График работы (org_id→CASCADE, name, **start_time/end_time `Time` без tz** — локальное время организации, `is_paused` — не выдаётся при старте новых смен, временное выключение, не удаление (`unified_soft_delete`); `duration_minutes`/`crosses_midnight` — вычисляемые Python-свойства, не колонки). Дней недели/дат/исключений нет — только время внутри суток (work_schedules) |
| `WorkScheduleRole` | `work_schedule_roles` | Назначение графика кастомной роли (schedule_id→CASCADE, role_id→`organization_roles` CASCADE, `UNIQUE(schedule_id, role_id)`) |
| `WorkScheduleLocation` | `work_schedule_locations` | Привязка графика к рабочей точке many-to-many (schedule_id/work_location_id → CASCADE, `UNIQUE(schedule_id, work_location_id)`). График с привязками — только на них; без привязок и без ролей — на ВСЕХ сотрудников (отличие от `checklist_template_locations`, где такой шаблон не выдаётся никому) |
| `WorkScheduleMemberOverride` | `work_schedule_member_overrides` | Личное исключение графика (schedule_id→CASCADE, member_id→`organization_members` CASCADE, `override_type` enum `add`/`remove` — свой enum-тип `scheduleoverridetype`, не переиспользует `checklist.OverrideType`, `UNIQUE(schedule_id, member_id)`) |
| `ShiftOvertimeRequest` | `shift_overtime_requests` | Заявка на переработку (shift_id→`shifts` CASCADE indexed, minutes 1–1440, comment обязателен, status enum `pending`/`approved`/`rejected` default `pending`, reviewed_by_user_id nullable→users SET NULL, reviewed_at, review_comment, created_at). Частичный уникальный индекс `(shift_id) WHERE status IN ('pending','approved')` — максимум одна активная заявка на смену; после `rejected` можно подать заново (work_schedules) |
| `OrganizationMemberRate` | `organization_member_rates` | История ставок участника (rate_amount_minor в копейках, rate_type hourly/per_shift, effective_from; UNIQUE (member_id, effective_from)) |
| `OrganizationPenaltyTemplate` | `organization_penalty_templates` | Шаблон штрафа организации (org_id→CASCADE, reason VARCHAR200, amount_minor int >0 копейки, currency RUB, is_deleted + deleted_at/deleted_by_user_id soft-delete (`unified_soft_delete`), created/updated_at). Источник снимка при назначении штрафа; индекс `(organization_id, is_deleted)` |
| `Penalty` | `penalties` | Назначенный штраф (org_id→CASCADE, member_id→organization_members CASCADE, shift_id nullable→SET NULL, template_id nullable→SET NULL, reason/amount_minor/currency/occurred_at — **снимок**, comment, created_by_user_id, is_deleted/deleted_by_user_id/deleted_at — снятие=soft-delete, created/updated_at). Индексы `(org_id,is_deleted)`, `(member_id,is_deleted)`, `(shift_id)`, `(occurred_at)`. Owner != member ⇒ owner оштрафовать нельзя |
| `PayrollAdjustmentCategory` | `payroll_adjustment_categories` | Категория ручных начислений (`payroll_breakdown`): org_id→CASCADE, name VARCHAR(100) (trim, 1..100), is_deleted/deleted_at/deleted_by_user_id (→users SET NULL) — soft-delete (ADR-003, восстановления нет), created_by_user_id→users, created/updated_at. Индексы `ix_payroll_adjustment_categories_org_is_deleted (organization_id, is_deleted)`, **частичный уникальный** `uq_payroll_adjustment_categories_org_name (organization_id, lower(name)) WHERE is_deleted = false` — имя уникально среди живых категорий без учёта регистра, после удаления его можно занять снова. Знак не задаёт |
| `PayrollAdjustment` | `payroll_adjustments` | Ручное начисление/удержание (`manual_time_entry`): org_id→CASCADE, member_id→organization_members CASCADE, shift_id nullable→SET NULL (необязательная привязка), category_id nullable→`payroll_adjustment_categories` SET NULL (`payroll_breakdown`, индекс `ix_payroll_adjustments_category_id`; NULL — «Без категории»; ссылка, не снимок — переименование категории видно везде), **amount_minor int, знаковая сумма (> 0 доплата, < 0 удержание), CHECK `!= 0`**, currency RUB, reason VARCHAR(200), comment nullable VARCHAR(500), occurred_at, created_by_user_id, is_deleted/deleted_by_user_id/deleted_at — отмена=soft-delete, created/updated_at. Индексы `(org_id,is_deleted)`, `(member_id,is_deleted)`, `(occurred_at)`. Без шаблонов (в отличие от `Penalty`) — симметрия «плюс/минус» без снимка reason/amount из справочника |
| `OrganizationRole` | `organization_roles` | Кастомная роль организации (org_id, name) |
| `WorkLocation` | `work_locations` | Рабочая точка (org_id, name, lat, lng, radius, address nullable VARCHAR512 — читаемый адрес, геокодинг в админке) |
| `OrganizationSettings` | `organization_settings` | Настройки организации (geo, **require_work_location bool NOT NULL default false** — требовать точку при старте, лимиты пауз; **auto_finish_hours удалён** (work_schedules) — заменён на **auto_finish_by_schedule bool default true**, **require_schedule bool default false**, **late_tolerance_minutes int default 0** (0–120), **overtime_request_days int default 7** (1–90), **early_start_minutes int default 0** (0–240, schedule_window_enforcement — допуск на ранний старт до планового начала графика), **checklist_grace_minutes int NOT NULL default 30** (0–240, `checklist_grace_period` — окно дозаполнения чек-листа после закрытия смены; `0` = дозаполнение запрещено, прежнее поведение), **checklist_incomplete_notify bool NOT NULL default true** (`checklist_notifications` — уведомлять руководителей о смене, закрытой с невыполненным обязательным чек-листом)) |
| `ChecklistTemplate` | `checklist_templates` | Шаблон чек-листа (org_id, name, type, is_required, is_deleted + deleted_at/deleted_by_user_id — soft-delete, `unified_soft_delete`) |
| `ChecklistTemplateItem` | `checklist_template_items` | Пункт шаблона (text, is_required, position, **photo_requirement** none/optional/required, **photo_source** camera/camera_or_gallery — VARCHAR32, дефолты none/camera) |
| `ChecklistRoleAssignment` | `checklist_role_assignments` | Привязка шаблона к роли |
| `ChecklistMemberOverride` | `checklist_member_overrides` | Личное переопределение (add/remove) |
| `ChecklistTemplateLocation` | `checklist_template_locations` | Привязка шаблона к рабочей точке many-to-many (`template_id`/`work_location_id` → CASCADE, `UNIQUE(template_id, work_location_id)`). Шаблон с привязками действует только на них; без привязок — на любой точке (`checklist_work_location`) |
| `ChecklistTemplateSchedule` | `checklist_template_schedules` | Привязка шаблона к графику many-to-many (`template_id`/`work_schedule_id` → CASCADE, `UNIQUE(template_id, work_schedule_id)`). При старте смены график — дополнительное AND-ограничение; экземпляры создаются снимком и дальше не меняются (`checklist_work_schedule`) |
| `ChecklistInstance` | `checklist_instances` | Экземпляр (снимок) чек-листа в смене (status: pending/completed/incomplete). Индексы: `shift_id`, **`template_id`** (checklist_reports — основной фильтр реестра), составной **`(shift_id, status)`** (checklist_reports — агрегаты сводки/фильтры) |
| `ChecklistInstanceItem` | `checklist_instance_items` | Заполненный пункт (is_completed, comment, completed_at, change_count, **photo_requirement**/**photo_source** — снимок настроек фото на старте смены) |
| `ChecklistItemPhoto` | `checklist_item_photos` | Фото-подтверждение пункта-экземпляра (instance_item_id→CASCADE индекс, file_id→`files.id` CASCADE **UNIQUE**, captured_at, latitude/longitude double precision nullable — антифрод-метка, position, created_at). Один файл = одна привязка |
| `ChecklistNotificationRule` | `checklist_notification_rules` | Правило уведомления шаблона (`checklist_notifications`): template_id→`checklist_templates` CASCADE indexed, `anchor` enum `checklist_notification_anchor` (`after_start`/`before_end`), `offset_minutes` int CHECK 1–1440, `recipient` enum `checklist_notification_recipient` (`employee`/`managers`), `position`, created_at/updated_at. UNIQUE `(template_id, anchor, offset_minutes, recipient)` DEFERRABLE INITIALLY DEFERRED; лимит 5 на шаблон — в сервисе |
| `ChecklistNotificationJob` | `checklist_notification_jobs` | Задание-снимок правила по экземпляру (`checklist_notifications`): organization_id→CASCADE indexed, checklist_instance_id→CASCADE indexed, rule_id nullable→`checklist_notification_rules` SET NULL indexed (`NULL` = правило удалено), снимок `recipient`/`anchor`/`offset_minutes`, `due_at`, `status` enum `checklist_notification_job_status` (`pending`/`sent`/`skipped`, default `pending`), `skip_reason` VARCHAR(32) nullable (`completed`/`shift_finished`/`rule_deleted`/`org_inactive`/`not_member` — только для `employee`/`no_recipients`/`error` — обработка упала с исключением), `processed_at`. Частичные индексы `(due_at) WHERE status='pending'` и UNIQUE `(checklist_instance_id, rule_id) WHERE rule_id IS NOT NULL` |
| `AuditLog` | `audit_logs` | Append-only журнал чувствительных действий (organization_id NULL→CASCADE, actor_user_id NULL→SET NULL, action, resource_type, resource_id, summary jsonb, ip_address, created_at). Системные авто-действия Celery — `actor_user_id = null`. Индексы `(organization_id, created_at DESC)`, `(actor_user_id)`, `(action)` |
| `File` | `files` | Чистый реестр блобов в S3 (storage_key UNIQUE, bucket, category enum-строка VARCHAR32, original_filename, content_type по реальному MIME, size_bytes, checksum_sha256 nullable, is_attached, organization_id NULL→CASCADE, owner_user_id→CASCADE, created/updated_at, **purged_at nullable timestamptz** — checklist_photo_retention: момент удаления ОБЪЕКТА из S3 по сроку хранения, `NULL`=объект на месте, строка `files` переживает удаление объекта). Привязка — FK со стороны фичи-потребителя (НЕ полиморфизм). Индексы `category`, `organization_id`, `owner_user_id`, `(is_attached, created_at)` (очистка сирот), частичный `ix_files_retention_candidates(category, created_at) WHERE purged_at IS NULL AND is_attached=true` (кандидаты `purge_expired_files` — **storage_housekeeping** расширил задачу с одного правила `checklist_photo` до трёх: `checklist_photo`/`shift_geo_photo`/`deleted_organization`, схема `files` не менялась). Enum `FileCategory`: checklist_photo/knowledge_base/avatar/**shift_geo_photo**/other (колонка — обычный VARCHAR(32) без CHECK, новая категория миграции не требует) |
| `KnowledgeNode` | `knowledge_nodes` | Узел дерева базы знаний (org_id→CASCADE, parent_id self-ref nullable→CASCADE — бесконечная вложенность, kind section/page VARCHAR16, title, icon nullable, position int, all_members bool — тумблер «видно всем», content jsonb nullable — блоки только для page, schema_version smallint=1, created_by→users SET NULL, created/updated_at). Индексы `(organization_id)`, `(parent_id)`, `(organization_id, parent_id, position)`. Только организационный режим |
| `KnowledgeNodeAccess` | `knowledge_node_access` | ACL-правило на узле (node_id→CASCADE, subject_type role/member VARCHAR16, role_id nullable→organization_roles CASCADE, member_user_id nullable→users CASCADE, effect allow/deny VARCHAR8, created_at). CHECK целостности субъекта; частичные UNIQUE `(node_id, role_id) WHERE role` и `(node_id, member_user_id) WHERE member`; индекс `(node_id)` |
| `KnowledgeNodeFile` | `knowledge_node_files` | Реестр привязок файла к странице (node_id→CASCADE, file_id→`files.id` CASCADE **UNIQUE**, created_at, PK(node_id,file_id)). «FK от потребителя» как `checklist_item_photos`: пока строка есть — файл `is_attached=true`. `UNIQUE(file_id)` ⇒ один файл = одна страница |
| `Notification` | `notifications` | Уведомление пользователя: лента (pull) и push через FCM (`web_push`: `push_status` enum `notification_push_status` (`pending`/`sent`/`skipped`) nullable, default `pending`, `NULL` у строк до фичи — не пушатся; `push_processed_at` nullable; частичный индекс `ix_notifications_push_pending (created_at) WHERE push_status = 'pending'`; наружу не отдаются) (user_id→`users` CASCADE, organization_id nullable→CASCADE — контекст события, type VARCHAR(48) без CHECK-ограничения — новый тип будущей фичи не требует миграции схемы, title, body nullable, payload jsonb nullable, is_read bool default false, read_at nullable, created_at). Индексы `(user_id, created_at DESC)` (лента), `(user_id, organization_id, created_at DESC)` (`ix_notifications_user_org_created` — фильтр ленты по организации, `notification_preferences`), `(user_id, is_read)` (счётчик/фильтр unread). Получатель — `User`, не `OrganizationMember` — работает и для сотрудника в организации, и для персонального режима. Producers: `employee_tests` (`test_assigned`), ручные смены/начисления, штрафы (`penalty_changed`), тарифы, `checklist_notifications` (`checklist_reminder`/`checklist_overdue`/`checklist_incomplete`) |
| `PushDevice` | `push_devices` | Устройство для push через FCM (`web_push`): user_id→`users` CASCADE indexed, `token` TEXT (FCM registration token, уникальность — индекс `uq_push_devices_token_md5` по `md5(token)`), `app` enum `push_device_app` (`mobile`/`admin`), `platform` enum `push_device_platform` (`web`/`android`/`ios`), `user_agent` VARCHAR(512) nullable, `created_at`, `last_seen_at` (каждая регистрация), `last_success_at` nullable, `failure_count` int default 0 и `last_error_at` nullable (мониторинг временных ошибок FCM: устройство из-за них не удаляется). Не больше 10 на пользователя; без регистрации 60 дней — удаляется плановой очисткой |
| `TestTemplate` | `test_templates` | Шаблон теста сотрудников (org_id→CASCADE, title, description nullable, pass_threshold_percent int default 70 (0–100), max_attempts int default 1 (≥1), reveal_answers bool default true, shuffle_questions bool default false — подсказка клиенту, is_deleted bool default false + deleted_at/deleted_by_user_id — не назначается/не проходится, soft-delete, `unified_soft_delete`). `question_count`/`total_points` — вычисляемые в ответах, не колонки (employee_tests) |
| `TestQuestion` | `test_questions` | Вопрос шаблона (template_id→`test_templates` CASCADE, text, type `single_choice`/`multiple_choice` VARCHAR(32) `native_enum=False`, points int default 1 (≥1), position) |
| `TestQuestionOption` | `test_question_options` | Вариант ответа вопроса (question_id→`test_questions` CASCADE, text VARCHAR(500), is_correct bool default false, position) |
| `TestAssignment` | `test_assignments` | Назначение шаблона сотруднику; денормализованный статус/результат — реестр результатов одним запросом (template_id→CASCADE, member_id→`organization_members` CASCADE, assigned_by_user_id nullable→users SET NULL, due_at nullable, status `assigned`/`in_progress`/`passed`/`failed` VARCHAR(16) default `assigned`, attempts_used int default 0, best_percent nullable, passed bool default false — sticky, last_attempt_at nullable, created_at). `UNIQUE(template_id, member_id)` — повторное назначение = upsert, обновляет только `due_at` |
| `TestAttempt` | `test_attempts` | Попытка-снимок прохождения (assignment_id→CASCADE, attempt_number int 1-based, status `in_progress`/`submitted` VARCHAR(16) default `in_progress`, score int default 0, max_score int — снимок суммы баллов на старте, percent int default 0, passed bool default false, **pass_threshold_percent int NOT NULL, без server_default** — снимок порога шаблона на старте попытки (ADR-003: правка порога после сдачи не двигает `passed` уже сданной попытки), started_at, submitted_at nullable). `UNIQUE(assignment_id, attempt_number)` |
| `TestAttemptQuestion` | `test_attempt_questions` | Снимок вопроса на момент старта попытки (attempt_id→CASCADE, template_question_id nullable→`test_questions` SET NULL — только трассировка, text/type/points — снимок, position) |
| `TestAttemptOption` | `test_attempt_options` | Снимок варианта + выбор сотрудника (attempt_question_id→CASCADE, template_option_id nullable→`test_question_options` SET NULL, text VARCHAR(500) — снимок, is_correct bool — снимок, скрыт от сотрудника до сдачи на уровне схемы ответа/не колонки, is_selected bool default false, position) |
| `Plan` | `plans` | Справочник тарифов (`tariffs`): `code` VARCHAR(32) PK (`start`/`standard`/`premium`, не surrogate uuid — фигурирует как FK и в сидах), name, price_minor int (копейки), currency default RUB, `max_employees`/`max_locations` nullable int (NULL = без лимита), `feature_fines`/`feature_test_import` bool default false, sort_order, is_active default true. Сидируется миграцией (`standard`: 500000/15/3/false/false; `premium`: 1000000/null/null/true/true; **tariff_start** `b5d1e7a3c902`: `start` 250000/5/1/false/false, sort_order 5, и `standard.feature_fines=true`); не редактируется из админки в v1. Порядок «дешевле/дороже» — по `price_minor`, при равенстве `sort_order` (`entitlements.list_active_plans_by_price`), не по кодам |
| `Subscription` | `subscriptions` | Подписка организации (`tariffs`): `organization_id` UNIQUE FK→organizations CASCADE, `plan_code` FK→plans.code RESTRICT, `status` VARCHAR(16) default `trialing` — **только ручные состояния** (`trialing`/`active`/`canceled`, обычный VARCHAR без CHECK/native enum, как `notifications.type`), `trial_ends_at`/`current_period_start`/`current_period_end` nullable timestamptz, `note` nullable VARCHAR(512), `last_expiry_notice_days` nullable int (антидубль уведомлений — сентинел `0` = subscription_suspended уже отправлен), `updated_by_user_id` nullable FK→users SET NULL. Индексы `current_period_end`, `trial_ends_at`. Эффективный статус (`past_due`/`suspended`) вычисляется на лету, не хранится — `services/entitlements.py` |
| `SubscriptionEvent` | `subscription_events` | Append-only журнал изменений подписки (`tariffs`): organization_id→CASCADE, `type` (`created`/`extended`/`plan_changed`/`status_changed`/`auto_suspended`, **online_payments:** `paid_online`/`payment_refunded`), `from_plan_code`/`to_plan_code`/`from_status`/`to_status`/`period_end_before`/`period_end_after` — до/после, `months`/`amount_minor` nullable (для `extended`/`paid_online`), `note`, `actor_user_id` nullable FK→users SET NULL (`null` = системное событие), **`payment_id` nullable FK→payments SET NULL (online_payments)** — какой онлайн-платёж породил событие, `NULL` у ручных операций. Индекс `(organization_id, created_at)`. Записи не редактируются и не удаляются |
| `BillingPeriod` | `billing_periods` | Справочник периодов продажи и скидки за предоплату (`online_payments`): `months` PK (1/3/6, не surrogate — сидируется миграцией), `discount_percent` (0/5/10), `is_active`, `sort_order`. Не редактируется из админки — маркетинговый параметр меняется миграцией, как `plans` |
| `Payment` | `payments` | Онлайн-платёж через ЮKassa (`online_payments`): organization_id→CASCADE, `kind` (`extend`/`upgrade`), `plan_code`→plans.code RESTRICT (для `upgrade` — целевой тариф, любой активный дороже текущего, tariff_start), `months` (для `upgrade` — `months_remaining`, сколько доплачено), `base_amount_minor`/`discount_percent`/`amount_minor`, `currency` default RUB, `status` (`pending`/`succeeded`/`canceled`/`refunded`, VARCHAR без CHECK), `provider` default `yookassa`, `provider_payment_id` nullable **UNIQUE частичный** (`WHERE NOT NULL`), `idempotence_key` (наш `Idempotence-Key` при создании в ЮKassa), `confirmation_url`, `is_test` (`yookassa_mode != live`), `paid_at`/`applied_at` nullable (**`applied_at` — идемпотентность применения**, см. `services/billing.py::apply_payment`), `subscription_event_id` nullable FK→subscription_events SET NULL, `cancellation_reason`, `provider_payload` JSONB (последний ответ провайдера целиком), `created_by_user_id` nullable FK→users SET NULL. Индексы `(organization_id, created_at)`, `status`. Записи не удаляются — финансовый след |

---

## Эндпоинты

| Метод | Путь | Описание | Авторизация |
|-------|------|----------|-------------|
| GET | `/health` | Проверка жизни | Нет |
| POST | `/api/v1/auth/register` | Регистрация | Нет |
| POST | `/api/v1/auth/verify` | Подтверждение email → auto-login | Нет |
| POST | `/api/v1/auth/resend-code` | Повторная отправка кода | Нет |
| POST | `/api/v1/auth/login` | Логин по `login` **или** `email` (ровно одно; старые билды шлют только `email`) — admin_created_accounts | Нет |
| POST | `/api/v1/auth/refresh` | Обновление пары токенов | Нет (refresh_token в body) |
| POST | `/api/v1/auth/logout` | Отзыв refresh-токена | Нет (refresh_token в body) |
| POST | `/api/v1/auth/oauth/google` | Вход/автолинк/регистрация через Google id_token | Нет (rate-limit `oauth_login_rate_limit`) |
| POST | `/api/v1/auth/oauth/apple` | Вход/автолинк/регистрация через Apple identity_token | Нет (rate-limit `oauth_login_rate_limit`) |
| GET | `/api/v1/auth/oauth/config` | Публичный конфиг для клиентов: какие провайдеры включены и их client_id (`?client_type=web\|ios\|android`) | Нет |
| GET | `/api/v1/admin/oauth-providers` | Список 5 комбинаций provider×client_type (заглушки для ненастроенных) | Bearer (super_admin) |
| PUT | `/api/v1/admin/oauth-providers/{provider}/{client_type}` | Upsert client_id/enabled одной комбинации | Bearer (super_admin) |
| GET | `/api/v1/users/me` | Текущий пользователь | Bearer |
| PATCH | `/api/v1/users/me` | Обновление профиля (name, phone) | Bearer |
| GET | `/api/v1/users/me/preferences` | Свои личные настройки `{preferences: {key: value}}`; опц. `prefix` — только ключи, начинающиеся с него (`table_column_settings`) | Bearer |
| PUT | `/api/v1/users/me/preferences/{key}` | Создать/целиком заменить значение (атомарный upsert); 409 `PREFERENCES_LIMIT_REACHED` при 200 ключах и новом ключе | Bearer |
| DELETE | `/api/v1/users/me/preferences/{key}` | Удалить настройку, идемпотентно `{deleted: 0\|1}` | Bearer |
| GET | `/api/v1/shifts` | История смен (пагинация, фильтры; `scope`=`all`/`personal`/`organization`+`organization_id` — срез контекста, default `all`, `shift_history_scope`). Элемент несёт additive `earnings` (shift_history_earnings) — `null` для персональных и не-`finished` смен | Bearer |
| GET | `/api/v1/shifts/stats` | Статистика: пресет `period` ЛИБО диапазон `date_from`/`date_to`; тот же `scope`/`organization_id`, что и у списка (`shift_history_scope`) — денег здесь нет и не будет (shift_history_earnings, вне scope) | Bearer |
| POST | `/api/v1/shifts/start` | Начать смену (org-смена — резолвит график по R1/R3, опц. `work_schedule_id`; опц. `geo_fallback_photo_id`+`geo_fallback_reason` вместо координат — старт по фото при недоступной геолокации, `shift_geo_photo_fallback`; персональная смена участника неудалённой организации — только с `personal_confirmed=true`, иначе `409 PERSONAL_SHIFT_NOT_CONFIRMED`, `personal_confirmed` вместе с `organization_id` — `422 VALIDATION_ERROR`, `shift_personal_guard`) | Bearer |
| GET | `/api/v1/shifts/{shift_id}` | Деталь СВОЕЙ смены по id (персональная или своя org-смена; чужая/несуществующая/удалённая → 404 SHIFT_NOT_FOUND). Объявлен после `/stats`/`/start` (shift_self_detail). Тот же `earnings`, что и в списке | Bearer |
| POST | `/api/v1/shifts/{id}/pause` | Поставить на паузу | Bearer |
| POST | `/api/v1/shifts/{id}/resume` | Возобновить | Bearer |
| POST | `/api/v1/shifts/{id}/finish` | Завершить (`finish_reason=manual`) | Bearer |
| POST | `/api/v1/shifts/{shift_id}/overtime` | Подать заявку на переработку (владелец завершённой смены, факт ≤ план) | Bearer |
| DELETE | `/api/v1/shifts/{shift_id}/overtime` | Отозвать свою заявку, пока `pending` (200, конверт `{data:null}` — не 204) | Bearer |
| POST | `/api/v1/organizations` | Создать организацию | Bearer (super_admin) |
| GET | `/api/v1/organizations/all` | Все организации системы | Bearer (super_admin) |
| GET | `/api/v1/organizations` | Мои организации | Bearer |
| GET | `/api/v1/organizations/{id}` | Получить организацию | Bearer |
| PATCH | `/api/v1/organizations/{id}` | Обновить организацию | Bearer |
| DELETE | `/api/v1/organizations/{id}` | Удалить организацию (soft) | Bearer |
| POST | `/api/v1/organizations/{id}/rotate-invite` | Ротация инвайт-кода | Bearer |
| POST | `/api/v1/organizations/join/{code}` | Присоединиться по коду | Bearer |
| POST | `/api/v1/organizations/{id}/members` | Завести сотрудника целиком со стороны организации: имя + опц. login/email (хотя бы одно) + пароль (генерируется, если не передан) — `password`/`login` в ответе один раз (admin_created_accounts) | Bearer (owner/admin; роль `admin` — только owner) |
| GET | `/api/v1/organizations/{id}/members` | Список участников | Bearer |
| DELETE | `/api/v1/organizations/{id}/members/{user_id}` | Удалить участника / выйти | Bearer |
| PATCH | `/api/v1/organizations/{id}/members/{user_id}/role` | Изменить роль участника | Bearer (owner/super_admin) |
| POST | `/api/v1/organizations/{id}/members/{user_id}/reset-password` | Сбросить пароль сотруднику, учётку которого завела ЭТА организация (иначе `403 PASSWORD_RESET_NOT_ALLOWED`); отзывает все refresh-токены (admin_created_accounts) | Bearer (owner/admin) |
| PATCH | `/api/v1/organizations/{id}/members/{user_id}` | Partial: задать/сбросить `display_name` (`member_display_name`) и/или сменить `login` учётки, заведённой этой организацией (иначе `403 PASSWORD_RESET_NOT_ALLOWED`, занят → `409 LOGIN_TAKEN`) | Bearer (owner/admin/super_admin) |
| POST | `/api/v1/organizations/{id}/locations` | Создать точку | Bearer |
| GET | `/api/v1/organizations/{id}/locations` | Список точек | Bearer |
| PATCH | `/api/v1/organizations/{id}/locations/{loc_id}` | Обновить точку | Bearer |
| DELETE | `/api/v1/organizations/{id}/locations/{loc_id}` | Удалить точку (каскадно снимает привязки чек-листов) | Bearer |
| GET | `/api/v1/organizations/{id}/locations/{loc_id}/checklist-templates` | Чек-листы точки (обратный срез; удалённые включены с `is_deleted=true`) | Bearer (owner/admin) |
| PUT | `/api/v1/organizations/{id}/locations/{loc_id}/checklist-templates` | Задать чек-листы точки (PUT, замена; та же таблица связей, что и `.../locations` выше) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/work-locations/nearby` | Точки организации в радиусе координат (`shift_start_location_choice`, `?latitude=&longitude=`), сортировка по расстоянию + `nearest_outside` | Bearer (org_member) |
| GET | `/api/v1/organizations/{id}/settings` | Настройки организации | Bearer (owner) |
| PATCH | `/api/v1/organizations/{id}/settings` | Обновить настройки (в т.ч. `checklist_incomplete_notify`); явный `null` в поле с NOT NULL колонкой → `422 VALIDATION_ERROR` (`NOT_NULL_SETTINGS_FIELDS`), у `max_pause_minutes`/`max_pauses_per_shift` `null` — «без ограничений» | Bearer (owner) |
| POST | `/api/v1/organizations/{id}/work-schedules` | Создать график работы | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/work-schedules` | Список графиков (+ role_ids/work_location_ids, опц. `include_paused`) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/work-schedules/{schedule_id}` | Детали графика | Bearer (owner/admin) |
| PATCH | `/api/v1/organizations/{id}/work-schedules/{schedule_id}` | Обновить график (правка времени не трогает уже начатые смены — там снимок) | Bearer (owner/admin) |
| DELETE | `/api/v1/organizations/{id}/work-schedules/{schedule_id}` | Удалить график (физически; у смен `work_schedule_id` → SET NULL, снимок остаётся) | Bearer (owner/admin) |
| PUT | `/api/v1/organizations/{id}/work-schedules/{schedule_id}/roles` | Назначить график ролям (PUT, замена) | Bearer (owner/admin) |
| PUT | `/api/v1/organizations/{id}/work-schedules/{schedule_id}/locations` | Задать точки графика (PUT, замена; пусто = действует на всех точках) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/work-schedules/{schedule_id}/assignments` | Кому назначен график (роли + точки + personal_add/remove) | Bearer (owner/admin) |
| PUT | `/api/v1/organizations/{id}/members/{user_id}/schedule-overrides` | Личные исключения графиков сотрудника (PUT, замена) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/members/{user_id}/schedules` | Эффективный набор графиков сотрудника (R1, + `source`) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/my-schedules` | Мои доступные графики + плановое окно "сейчас" + `can_start_now`/`early_start_minutes` (S1, schedule_window_enforcement) (мобилка, старт смены); owner → пустой список | Bearer (org_member) |
| PATCH | `/api/v1/organizations/{id}/shifts/{shift_id}/schedule` | Сменить график у смены (R7); `scheduled_*` пересчитываются от неизменного `started_at`, `finished_at` не трогается | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/overtime-requests` | Реестр заявок на переработку (фильтры status/user_ids/период, пагинация) | Bearer (owner/admin) |
| PATCH | `/api/v1/organizations/{id}/overtime-requests/{request_id}` | Согласовать/отклонить заявку на переработку | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/shifts` | Смены сотрудников (обогащены identity сотрудника; опц. `checklists` — фильтр по состоянию чек-листов, checklist_reports; опц. `include_deleted`/`only_manual` — manual_time_entry; опц. `geo_fallback` — старт без геопроверки, shift_geo_photo_fallback); `penalties_summary` `{count, total_minor, currency}` — живые штрафы смены, `null` без права `penalties`/`view` (shift_penalties_column) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/shifts/{shift_id}` | Деталь смены сотрудника (кликабельная карточка); `penalties_summary` — как в списке (shift_penalties_column) | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/shifts` | Создать смену вручную задним числом (сразу finished, finish_reason=manual, чек-листы не создаются) — manual_time_entry | Bearer (owner/admin, **не** super_admin) |
| PATCH | `/api/v1/organizations/{id}/shifts/{shift_id}` | Изменить смену вручную; для active/paused передача finished_at завершает её задним числом — manual_time_entry | Bearer (owner/admin, **не** super_admin) |
| DELETE | `/api/v1/organizations/{id}/shifts/{shift_id}` | Удалить смену (soft-delete; опц. query `note`) — manual_time_entry | Bearer (owner/admin, **не** super_admin) |
| POST | `/api/v1/organizations/{id}/shifts/{shift_id}/restore` | Восстановить удалённую смену (идемпотентно для уже неудалённой) — manual_time_entry | Bearer (owner/admin, **не** super_admin) |
| POST | `/api/v1/organizations/{id}/adjustments` | Создать ручное начисление/удержание (знаковая сумма, не привязано к интервалу времени) — manual_time_entry | Bearer (owner/admin, **не** super_admin) |
| GET | `/api/v1/organizations/{id}/adjustments` | Список активных начислений (фильтры member_id/shift_id/`category_id` (uuid или `none`)/период/`include_deleted`, пагинация) — manual_time_entry, payroll_breakdown | Bearer (owner/admin, **не** super_admin) |
| PATCH | `/api/v1/organizations/{id}/adjustments/{adjustment_id}` | Исправить начисление (member_id неизменен) — manual_time_entry | Bearer (owner/admin, **не** super_admin) |
| DELETE | `/api/v1/organizations/{id}/adjustments/{adjustment_id}` | Отменить начисление (soft-delete) — manual_time_entry | Bearer (owner/admin, **не** super_admin) |
| POST | `/api/v1/organizations/{id}/adjustments/{adjustment_id}/restore` | Восстановить отменённое начисление (409 если не отменено, `unified_soft_delete`) | Bearer (owner/admin, **не** super_admin) |
| GET | `/api/v1/organizations/{id}/my-adjustments` | Мои начисления за период — manual_time_entry | Bearer (org_member; owner → 403) |
| GET | `/api/v1/organizations/{id}/adjustment-categories` | Категории начислений (`include_deleted`, сортировка lower(name), без пагинации; `adjustments_count` — неотменённые начисления категории) — payroll_breakdown | Bearer (owner/admin, **не** super_admin) |
| POST | `/api/v1/organizations/{id}/adjustment-categories` | Создать категорию (`409 ADJUSTMENT_CATEGORY_DUPLICATE` — живая с тем же именем без учёта регистра, в т.ч. на гонке уникального индекса) | Bearer (owner/admin, **не** super_admin; подписка) |
| PATCH | `/api/v1/organizations/{id}/adjustment-categories/{category_id}` | Переименовать (удалённая/чужая → `404 ADJUSTMENT_CATEGORY_NOT_FOUND`, дубль → 409) | Bearer (owner/admin, **не** super_admin; подписка) |
| DELETE | `/api/v1/organizations/{id}/adjustment-categories/{category_id}` | Soft-delete категории, ответ `{deleted: true}` как у `DELETE .../adjustments/{id}`; начисления сохраняют категорию | Bearer (owner/admin, **не** super_admin; подписка) |
| GET | `/api/v1/organizations/{id}/checklist-instances` | Реестр экземпляров чек-листов организации (фильтры user_id/template_id/type/status/state/is_required/work_location_id/период, сортировка, пагинация; checklist_reports) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/stats` | Статистика организации: пресет `period` ЛИБО диапазон `date_from`/`date_to` | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/roles` | Создать кастомную роль | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/roles` | Список ролей | Bearer (member) |
| PATCH | `/api/v1/organizations/{id}/roles/{role_id}` | Переименовать | Bearer (owner/admin) |
| DELETE | `/api/v1/organizations/{id}/roles/{role_id}` | Удалить (SET NULL у members) | Bearer (owner/admin) |
| PATCH | `/api/v1/organizations/{id}/members/{user_id}/custom-role` | Назначить/снять кастомную роль | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/checklist-templates` | Создать шаблон (опц. `notification_rules`, до 5) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/checklist-templates` | Список шаблонов (опц. `include_deleted`); у каждого элемента — полный `notification_rules` | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}` | Детали с пунктами, `schedule_ids`, `notification_rules` | Bearer (owner/admin) |
| PATCH | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}` | Обновить шаблон; `notification_rules` — полный желаемый список (по `id` — на месте, без `id` — новое, отсутствующие удаляются; не передано — не трогается) | Bearer (owner/admin) |
| DELETE | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}` | Удалить (soft-delete; было «архивировать» до `unified_soft_delete`) | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}/restore` | Восстановить удалённый шаблон (409 если не удалён) | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}/items` | Добавить пункт | Bearer (owner/admin) |
| PATCH | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}/items/{item_id}` | Обновить пункт | Bearer (owner/admin) |
| DELETE | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}/items/{item_id}` | Удалить пункт | Bearer (owner/admin) |
| PUT | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}/items/reorder` | Изменить порядок | Bearer (owner/admin) |
| PUT | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}/roles` | Назначить ролям (PUT) | Bearer (owner/admin) |
| PUT | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}/locations` | Задать точки шаблона (PUT, замена); пустой список снимает все привязки | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}/assignments` | Кому назначен (+ `location_ids`) | Bearer (owner/admin) |
| PUT | `/api/v1/organizations/{id}/members/{user_id}/checklist-overrides` | Личные overrides bulk (PUT) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/members/{user_id}/checklist-overrides` | Список личных overrides сотрудника | Bearer (owner/admin/self) |
| PUT | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}/personal/{user_id}` | Upsert override (шаблон, сотрудник) | Bearer (owner/admin) |
| DELETE | `/api/v1/organizations/{id}/checklist-templates/{tpl_id}/personal/{user_id}` | Снять override (идемпотентно) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/members/{user_id}/checklists` | Эффективные чек-листы (+ `location_ids`; опц. `work_location_id` — фильтр `matches_location`) | Bearer (owner/admin/self) |
| GET | `/api/v1/shifts/{shift_id}/checklists` | Экземпляры чек-листов смены (items_summary: total, completed, satisfied_count, photos_required_missing — один GROUP BY) | Bearer (владелец смены / owner / admin) |
| GET | `/api/v1/shifts/{shift_id}/checklists/{instance_id}` | Детали экземпляра (+max_photos_per_item, по каждому пункту photos[] со свежими presigned URL; сбой storage → url=null без 502) | Bearer |
| PATCH | `/api/v1/shifts/{shift_id}/checklists/{instance_id}/items/{item_id}` | Отметить пункт | Bearer (владелец смены) |
| POST | `/api/v1/shifts/{shift_id}/checklists/{instance_id}/items/{item_id}/photos` | Привязать загруженный файл checklist_photo к пункту (FOR UPDATE на пункт; PHOTO_NOT_ALLOWED/PHOTO_LIMIT_EXCEEDED/PHOTO_FILE_INVALID) | Bearer (владелец активной смены) |
| DELETE | `/api/v1/shifts/{shift_id}/checklists/{instance_id}/items/{item_id}/photos/{photo_id}` | Отвязать и удалить фото (объект S3 + строка files); ответ `{data:null,error:null}` | Bearer (владелец активной смены) |
| POST | `/api/v1/organizations/{id}/members/{member_id}/rates` | Назначить ставку (новая запись истории) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/members/{member_id}/rates` | История ставок участника (effective_from DESC) | Bearer (owner/admin) |
| PATCH | `/api/v1/organizations/{id}/members/{member_id}/rates/{rate_id}` | Исправить запись истории | Bearer (owner/admin) |
| DELETE | `/api/v1/organizations/{id}/members/{member_id}/rates/{rate_id}` | Удалить запись истории | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/payroll` | Отчёт по зарплате за период (`date_from`/`date_to` включительно); опц. `granularity`/`user_ids`/`location_ids`/`tz`/`only_missing_rate` | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/payroll/export` | Бинарный `.xlsx` (листы «Сводка»+«Детализация», при `include_adjustments` — «Начисления и удержания», при `include_penalties` — «Штрафы»); те же фильтры, `granularity` default `day` | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/my-earnings` | Личный заработок за период + current_rate (+ penalty/net) | Bearer (member; owner → 403) |
| POST | `/api/v1/organizations/{id}/penalty-templates` | Создать шаблон штрафа | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/penalty-templates` | Список активных шаблонов | Bearer (owner/admin) |
| PATCH | `/api/v1/organizations/{id}/penalty-templates/{tid}` | Исправить шаблон (не меняет выданные штрафы) | Bearer (owner/admin) |
| DELETE | `/api/v1/organizations/{id}/penalty-templates/{tid}` | Удалить шаблон (soft-delete) | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/penalty-templates/{tid}/restore` | Восстановить шаблон (409 если не удалён, `unified_soft_delete`) | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/penalties` | Назначить штраф (снимок reason/amount из шаблона или кастом) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/penalties` | Список штрафов (фильтры member_id/shift_id/период/`include_deleted`, пагинация) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/penalties/{pid}` | Деталь штрафа (снятый → 404) | Bearer (owner/admin) |
| PATCH | `/api/v1/organizations/{id}/penalties/{pid}` | Исправить штраф (member_id неизменен) | Bearer (owner/admin) |
| DELETE | `/api/v1/organizations/{id}/penalties/{pid}` | Снять штраф (soft-delete; любой owner/admin) | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/penalties/{pid}/restore` | Восстановить снятый штраф (409 если не снят, `unified_soft_delete`) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/my-penalties` | Мои штрафы за период | Bearer (member; owner → 403) |
| GET | `/api/v1/admin/users` | Список пользователей платформы (поиск, фильтры role/is_verified, sort, пагинация) | Bearer (super_admin) |
| GET | `/api/v1/admin/users/{user_id}` | Детали пользователя + агрегаты (owned/member orgs, shifts) | Bearer (super_admin) |
| PATCH | `/api/v1/admin/users/{user_id}/role` | Сменить глобальную роль (нельзя разжаловать себя) | Bearer (super_admin) |
| GET | `/api/v1/admin/organizations` | Обзор всех организаций (owner_email, member_count, фильтры) | Bearer (super_admin) |
| GET | `/api/v1/admin/stats` | Сводная статистика платформы (дашборд) | Bearer (super_admin) |
| GET | `/api/v1/organizations/{id}/audit-logs` | Лента аудита организации (фильтры action/actor/даты, пагинация, created_at DESC) | Bearer (owner/admin) |
| POST | `/api/v1/files` | Загрузка файла (multipart: file/category/organization_id); валидация размера и реального MIME, presigned GET в ответе | Bearer (право по category) |
| GET | `/api/v1/files/{file_id}` | Метаданные + свежий presigned GET URL (обновление протухшей ссылки) | Bearer (uploader/admin-owner/member по category) |
| DELETE | `/api/v1/files/{file_id}` | Удаление объекта + строки; привязанный → `FILE_IN_USE` (409), повтор → `FILE_NOT_FOUND` (404) | Bearer (uploader/admin-owner/super_admin) |
| POST | `/api/v1/organizations/{org_id}/knowledge/nodes` | Создать раздел/страницу (parent в org или корень) | Bearer (owner/admin/super_admin) |
| GET | `/api/v1/organizations/{org_id}/knowledge/nodes` | Дерево; owner/admin/super — всё, employee — по ACL (доступные узлы + разделы-предки) | Bearer (member/super_admin) |
| PUT | `/api/v1/organizations/{org_id}/knowledge/nodes/reorder` | Переупорядочить детей одного родителя (полный набор `ordered_ids`) | Bearer (owner/admin/super_admin) |
| GET | `/api/v1/organizations/{org_id}/knowledge/nodes/{node_id}` | Деталь + breadcrumbs; page — блоки с presigned; employee без allow → 404 | Bearer (member/super_admin) |
| PATCH | `/api/v1/organizations/{org_id}/knowledge/nodes/{node_id}` | Partial (title/icon/all_members/content/parent_id/position); пересчёт привязок файлов | Bearer (owner/admin/super_admin) |
| DELETE | `/api/v1/organizations/{org_id}/knowledge/nodes/{node_id}` | Удалить узел и поддерево; файлы поддерева — из S3/files до каскада | Bearer (owner/admin/super_admin) |
| GET | `/api/v1/organizations/{org_id}/knowledge/nodes/{node_id}/access` | Собственные ACL-правила узла + all_members | Bearer (owner/admin/super_admin) |
| PUT | `/api/v1/organizations/{org_id}/knowledge/nodes/{node_id}/access` | Bulk-замена набора правил + all_members (атомарно) | Bearer (owner/admin/super_admin) |
| GET | `/api/v1/notifications` | Лента уведомлений (`created_at DESC`, опц. `unread=true`, опц. `organization_id` — фильтр по организации без проверки текущего членства, `notification_preferences`); элемент — `{id, type, title, body, organization_id, payload, is_read, created_at}` (`organization_id` — с `checklist_notifications`) | Bearer |
| GET | `/api/v1/notifications/unread-count` | Счётчик непрочитанных (для бейджа колокольчика; опц. `organization_id`) | Bearer |
| GET | `/api/v1/notifications/preferences` | Настройки уведомлений по всем активным организациям пользователя (`my_role`, `enabled`, `available_groups`, `groups`), `lower(name) ASC, id ASC` (`notification_preferences`) | Bearer |
| PATCH | `/api/v1/notifications/preferences/{organization_id}` | Частичное обновление `enabled`/`groups` организации (атомарный upsert, не блокируется `SUBSCRIPTION_INACTIVE`) (`notification_preferences`) | Bearer (owner/member org) |
| GET | `/api/v1/notifications/{id}` | Одно своё уведомление в формате элемента ленты (`web_push`: открыть по нажатию на push); чужое/нет — `404 NOTIFICATION_NOT_FOUND` | Bearer |
| POST | `/api/v1/notifications/{id}/read` | Пометить прочитанным (идемпотентно) | Bearer |
| POST | `/api/v1/notifications/read-all` | Пометить все прочитанными (только свои непрочитанные; опц. `organization_id`) | Bearer |
| GET | `/api/v1/push/config` | `{enabled, web_vapid_key}`: `enabled` — есть учётные данные Firebase и VAPID-ключ; ключ отдаётся только при `enabled` (`web_push`) | Bearer |
| POST | `/api/v1/push/devices` | Регистрация устройства `{token, app, platform, user_agent?}` (`token` 1–4096 символов, `app` `mobile`/`admin`, `platform` `web`/`android`/`ios`) → `201 {id, app, platform, created_at}`; upsert по токену (перенос, лимит 10, идемпотентно) | Bearer |
| DELETE | `/api/v1/push/devices/{id}` | Удалить своё устройство → `204`; чужое/нет — `404 PUSH_DEVICE_NOT_FOUND` | Bearer |
| POST | `/api/v1/organizations/{id}/test-templates` | Создать шаблон теста (вложенно вопросы/варианты; то же тело — формат импорта) | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/test-templates/validate` | Сухая проверка тела шаблона без создания | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/test-templates` | Список шаблонов (+`question_count`/`total_points`/`assignments_count`), опц. `include_deleted` (было `archived: bool|None` до `unified_soft_delete`) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/test-templates/{tpl_id}` | Детали шаблона с вопросами (с `is_correct`) | Bearer (owner/admin) |
| PATCH | `/api/v1/organizations/{id}/test-templates/{tpl_id}` | Обновить мету и/или полностью заменить `questions`; не трогает уже сданные попытки; удалённый шаблон → `400 TEST_TEMPLATE_DELETED` | Bearer (owner/admin) |
| DELETE | `/api/v1/organizations/{id}/test-templates/{tpl_id}` | Удалить (soft-delete); заменил упразднённый `PATCH .../archive` (`unified_soft_delete`) | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/test-templates/{tpl_id}/restore` | Восстановить удалённый шаблон (409 если не удалён) | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/test-templates/{tpl_id}/assignments` | Назначить тест сотрудникам (upsert по `(template_id, member_id)`; для новых — уведомление `test_assigned`) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/test-templates/{tpl_id}/assignments` | Назначения одного теста (+`last_attempt_id`) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/test-assignments` | Реестр результатов по всей организации (фильтры `template_id`/`member_id`/`status`, опц. `include_deleted` — по умолчанию скрывает назначения удалённых шаблонов, пагинация, +`last_attempt_id`) | Bearer (owner/admin) |
| DELETE | `/api/v1/organizations/{id}/test-assignments/{assignment_id}` | Снять назначение — безвозвратно, при любом статусе/числе попыток (каскад попыток+снимков, чистка уведомления `test_assigned`) | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}/test-attempts/{attempt_id}` | Разбор попытки для админа (вопросы-снимки, выбор сотрудника, верные ответы, баллы) | Bearer (owner/admin) |
| GET | `/api/v1/my/test-assignments` | Мои назначенные тесты (по всем организациям либо одной `organization_id`, фильтр `status`, пагинация `limit`/`offset`; конверт `{items,total,limit,offset}`, `created_at DESC`; назначения удалённых шаблонов не отдаются) | Bearer |
| GET | `/api/v1/my/test-assignments/{assignment_id}` | Детали назначения + список моих попыток (удалённый шаблон → `404 TEST_ASSIGNMENT_NOT_FOUND`) | Bearer |
| POST | `/api/v1/my/test-assignments/{assignment_id}/attempts` | Начать новую попытку (снимок шаблона; открытая `in_progress` возвращается повторно) | Bearer |
| GET | `/api/v1/my/test-attempts/{attempt_id}` | Моя попытка (`in_progress` — без `is_correct`; `submitted` — итоги + верные ответы, если `reveal_answers`) | Bearer |
| POST | `/api/v1/my/test-attempts/{attempt_id}/submit` | Сдать попытку (грейдинг all-or-nothing, обновляет денорм `test_assignments`) | Bearer |
| GET | `/api/v1/plans` | Витрина тарифов (`is_active=true`, по `sort_order`) | Bearer |
| GET | `/api/v1/organizations/{id}/subscription` | Состояние подписки: эффективный статус, границы периода, `grace_ends_at`, `days_left`, `is_read_only`, лимиты/фичи эффективные, usage | Bearer (owner/admin) |
| GET | `/api/v1/organizations/{id}` | (additive) поле `subscription` — тот же объект, что выше, только owner/admin/super_admin; для employee и в списочных эндпоинтах — `null` | Bearer |
| GET | `/api/v1/admin/subscriptions` | Реестр подписок всех организаций (фильтры `status`/`plan_code`/`q`/`expiring_soon`, сортировка по умолчанию — ближайшее окончание сверху; элемент списка содержит эффективные `limits`) | Bearer (super_admin) |
| GET | `/api/v1/admin/subscriptions/summary` | Сводка: разбивка по эффективному статусу/по тарифу, MRR (сумма цен активных), число истекающих в 7 дней | Bearer (super_admin) |
| PATCH | `/api/v1/admin/organizations/{id}/subscription` | Ручная правка (все поля опциональны); `status=active` требует `current_period_end` | Bearer (super_admin) |
| POST | `/api/v1/admin/organizations/{id}/subscription/extend` | «Оплачено» — продлить на N месяцев от большей из (сегодня, конец периода); сбрасывает антидубль уведомлений | Bearer (super_admin) |
| GET | `/api/v1/admin/organizations/{id}/subscription/events` | Append-only журнал подписки, новые сверху | Bearer (super_admin) |
| GET | `/api/v1/billing/config` | Состояние платёжного модуля: `enabled`/`mode`/`provider` (секреты не отдаются) — online_payments | Bearer |
| GET | `/api/v1/organizations/{id}/billing/options` | Витрина: суммы продления 1/3/6 мес (скидка 0/5/10%) по всем активным тарифам (при эффективном статусе `active` — только текущий тариф, tariff_start) + `upgrades[]` — по элементу на каждый активный тариф дороже текущего (по возрастанию цены, `to_plan_code`/`to_plan_name` всегда заполнены, пусто — текущий самый дорогой; доплата выше лимита — `available=false`, `reason=amount_limit`); `upgrade` — **deprecated** (апгрейд до самого дорогого, `already_premium` на самом дорогом; удалить после выкатки админки), tariff_start; работает и в `suspended` — online_payments | Bearer (owner/admin) |
| POST | `/api/v1/organizations/{id}/billing/checkout` | Создать платёж в ЮKassa (сумма считается на сервере); `kind=upgrade` — `plan_code` любого активного тарифа дороже текущего, иначе 422 `VALIDATION_ERROR`; `kind=extend` на другой тариф при эффективном статусе `active` — 422 `VALIDATION_ERROR` (дороже — «доплатой», дешевле — «после окончания периода (до даты)», tariff_start); pending младше 15 мин с теми же параметрами переиспользуется; работает и в `suspended` — online_payments | Bearer (owner/admin) |
| POST | `/api/v1/billing/yookassa/webhook` | Уведомления ЮKassa (`payment.succeeded`/`payment.canceled`/`refund.succeeded`); IP сверяется со списком сетей ЮKassa до разбора тела — online_payments | Публичный (без JWT) |
| GET | `/api/v1/organizations/{id}/billing/payments/{payment_id}` | Статус платежа; `pending` старше 10с — сервер сам опрашивает провайдера и применяет платёж — online_payments | Bearer (owner/admin + super_admin) |
| GET | `/api/v1/organizations/{id}/billing/payments` | История платежей организации, новые сверху — online_payments | Bearer (owner/admin + super_admin) |
| GET | `/api/v1/admin/payments` | Платёжный реестр платформы (фильтры `status`/`organization_id`/`is_test`/`date_from`/`date_to`; `totals` — succeeded, без тестовых) — online_payments | Bearer (super_admin) |

> **Файловое хранилище (file_storage).** Единый слой хранения поверх S3-совместимого storage (локально MinIO, в проде managed S3 — переезд = смена `S3_*` env, без правок кода). Загрузка идёт **через бэкенд** (multipart → API → storage), доступ к объектам **приватный** — клиент качает по **presigned GET URL** с коротким TTL (`S3_PRESIGN_EXPIRE_SECONDS`), который генерирует бэк. `files` — чистый реестр блобов (`File`); привязка к бизнес-сущности делается со стороны фичи-потребителя FK на `files.id` (НЕ полиморфизм) — целостность и `ON DELETE` каскады. Категория (`FileCategory`) задаёт префикс ключа, политику (лимит размера + разрешённые MIME, таблица `CATEGORY_POLICIES` в `services/file_storage.py`) и права: `checklist_photo` — любой member org; `knowledge_base` — admin/owner org; `avatar`/`other` — персональные. Реальный MIME определяется по сигнатуре содержимого (`filetype`), а не по заголовку multipart; имя в ключе — всегда UUID (anti path-traversal/коллизии), исходное имя хранится для `Content-Disposition`. **presigned + MinIO:** бэк ходит в storage по внутреннему `S3_ENDPOINT_URL`, но presigned-ссылка генерируется клиентом на публичном `S3_PUBLIC_ENDPOINT_URL` (подпись сразу от публичного хоста; в managed-S3 оба совпадают). Прямой стрим байтов через бэк не делаем. Жизненный цикл: строка создаётся с `is_attached=false`, потребитель ставит `true` при привязке; сироты (`is_attached=false`, старше `ORPHAN_FILE_TTL_HOURS`) подбирает Celery `cleanup_orphan_files` — батчами, строка удаляется только если объект в S3 реально удалён (или уже отсутствовал), при `StorageError` строка остаётся для повтора следующим часовым запуском. **storage_housekeeping** добавил вторую линию защиты для объектов, у которых `files`-строки вовсе НЕТ (падение коммита после `put_object`, сбой `delete_file`) — еженедельная `reconcile_storage_objects` (см. таблицу beat ниже); `core/storage.py` получил постраничный `list_objects_page` (`ListObjectsV2` + continuation token, ключ/размер/`LastModified`) специально под неё. Ошибки — `FileError` (`FILE_NOT_FOUND`/`FILE_TOO_LARGE`/`UNSUPPORTED_FILE_TYPE`/`INVALID_FILE_CATEGORY`/`FILE_IN_USE`/`STORAGE_UNAVAILABLE`/**`FILE_PURGED`** (410) — checklist_photo_retention: `GET /files/{id}` для файла с `purged_at != null`, проверяется ПОСЛЕ проверки доступа).

> **Фото-подтверждения чек-листов (checklist_photos).** Пункт шаблона несёт `photo_requirement` (none/optional/required) и `photo_source` (camera/camera_or_gallery — подсказка UI, сервер источник **не** enforce-ит); при `requirement=none` source нормализуется к camera. На старте org-смены настройки копируются снимком в `checklist_instance_items` (правка шаблона на уже созданные экземпляры не влияет). Загрузка файла — через существующий `POST /api/v1/files` (категория `checklist_photo`); фича только **привязывает** загруженный `file_id` к пункту-экземпляру (`checklist_item_photos`, UNIQUE на `file_id`). Привязка/отвязка — только владелец активной смены, под `SELECT ... FOR UPDATE` на пункт (защита лимита `CHECKLIST_MAX_PHOTOS_PER_ITEM`); проблема с файлом-кандидатом (нет/чужой/другая org/не `checklist_photo`/уже привязан) → единый `PHOTO_FILE_INVALID`. Привязка ставит `files.is_attached=true`; отвязка снимает флаг и зовёт `delete_file` (объект S3 + строка `files`, связь уходит каскадом). Статус экземпляра считает **единая** функция `_recompute_instance_status` по критерию **satisfied** = `is_completed AND (photo_requirement != required OR photos_count >= 1)`; вызывается из PATCH пункта и привязки/отвязки фото, поэтому `finalize_shift_checklists` (и его sync-двойник) по-прежнему доверяют хранимому статусу. Режим **мягкий**: отметить пункт без фото и завершить смену можно — отсутствие обязательного фото лишь даёт `pending`→`incomplete` и `has_incomplete_required_checklists`. Деталь экземпляра отдаёт по каждому фото свежий presigned GET (батч-подпись одним клиентом, без N+1); при недоступности storage — `url=null` без 502 (клиент дотянет через `GET /files/{id}`). `items_summary` списка получил `satisfied_count` (честный прогресс) и `photos_required_missing` (бейдж «нужно фото») — одним GROUP BY. **Privacy-долг (частично закрыт checklist_photo_retention, дальше — storage_housekeeping):** `cleanup_shift_photo_files` (в `services/checklist_instance.py`) удаляет файлы привязанных фото смены ДО каскадного сноса связей, НО прямого триггера нет — смены не hard-удаляются; `cleanup_orphan_files` не подбирает `is_attached=true`, поэтому фото ещё живых смен, не дошедшие до срока хранения, при гипотетическом hard-delete смены остались бы объектами S3 (для смен — по-прежнему открытый долг). Для **организаций** он закрыт: org — soft-delete (`is_deleted`/`deleted_at`), и правило `deleted_organization` задачи `purge_expired_files` удаляет объекты ВСЕХ файлов такой организации (любая категория) через `DELETED_ORG_FILE_RETENTION_DAYS` после `deleted_at` — восстановления org нет, так что после срока файлы никому не видны и физически освобождены. Регулярный срок хранения (ниже) страхует общий случай для живых организаций — раз в сутки, независимо от судьбы смены.

> **Срок хранения файлов и сверка хранилища (checklist_photo_retention → storage_housekeeping).** Решение владельца: фото чек-листов хранятся `CHECKLIST_PHOTO_RETENTION_DAYS` дней от `files.created_at` (default/prod **30**), фото старта смены без геопроверки (`shift_geo_photo`, лицо сотрудника) — `SHIFT_GEO_PHOTO_RETENTION_DAYS` (default/prod **90**), файлы удалённой организации (любая категория) — `DELETED_ORG_FILE_RETENTION_DAYS` после `organizations.deleted_at` (default/prod **30**); `0` на любой из трёх переменных выключает именно её правило. Затем ОБЪЕКТ удаляется из S3 — единая Celery `purge_expired_files` (заменила `purge_expired_checklist_photos`, beat ежедневно 02:00 UTC), правила выполняются по очереди, файл под несколько правил обрабатывает первое же (см. таблицу beat выше). Строка `files` (и связь `checklist_item_photos` для чек-листов) остаются: история чек-листа (кто/когда/где, `captured_at`/`latitude`/`longitude`) не меняется, удалённое по сроку фото по-прежнему считается предоставленным — `photos_count`/`satisfied_count`/`photos_required_missing` и статус экземпляра пересчёту не подлежат. Механизм — на уровне реестра `files` (`purged_at`), не таблицы фото. `PhotoResponse` несёт `purged_at` (когда удалено; `null` — объект на месте) и `expires_at` (когда будет удалено = `created_at + N дней`; `null`, если уже удалено или `retention_days=0`; расширение касается только `checklist_photo` — правило `deleted_organization` на `expires_at` не влияет, фото удалённой организации никто не видит); для удалённого фото `url`/`url_expires_at` — всегда `null`, presigned не генерируется (`_collect_files` в `api/v1/checklist_instances.py` исключает `purged_at != null` из батч-презайна). `GET /api/v1/files/{id}` для удалённого файла отдаёт `410 FILE_PURGED` (после проверки доступа — чужой/несуществующий остаётся 403/404). Отвязка (`DELETE .../photos/{id}`) удалённого по сроку фото пропускает вызов `storage.delete_object` — тот же `delete_file` (`services/file_storage.py`), проверка `purged_at` внутри него, используется и `cleanup_shift_photo_files`. `delete_file` в остальном не изменён — известный баг «строка удаляется даже при `StorageError`» там остаётся (вне scope). Этот же баг и падение коммита после `put_object` оставляют объекты S3 без строки `files` — их подбирает еженедельная `reconcile_storage_objects` (`STORAGE_RECONCILE_ENABLED`, default `false`/прод `true`): постранично проходит ТОЛЬКО префиксы `CATEGORY_POLICIES`, кандидат — объект старше `ORPHAN_FILE_TTL_HOURS` без строки `files` или со строкой, но уже `purged_at != null` (пережил удаление); предохранитель `STORAGE_RECONCILE_MAX_DELETES` не даёт снести НИЧЕГО, если кандидатов подозрительно много (не тот бакет/БД). Бэкап файлового хранилища сознательно не делается (решение владельца 2026-09-13): фото живут ограниченный срок, БД бэкапится отдельно (`docs/proposals/storage-housekeeping.md`). EXIF на сервере не удаляется (вне scope — видимый штамп и координаты и так фиксируют время/место).

> **Окно дозаполнения чек-листа после закрытия смены (`checklist_grace_period`).**
> Настройка организации `checklist_grace_minutes` (0–240, default **30**,
> server_default той же миграцией — все существующие организации получают окно
> автоматически) задаёт, сколько минут после `Shift.finished_at` разрешено
> дозаполнять чек-листы завершённой смены теми же операциями, что и на активной
> (отметка пункта, комментарий, привязка/отвязка фото). `0` — прежнее поведение
> (`SHIFT_FINISHED` сразу). Окно считается от **фактического** `finished_at`
> (не планового `scheduled_end_at`) и распространяется на авто-завершённые смены
> (`auto_finish_stale_shifts`/inline-авто-финиш) — сотрудник тем более не знал о
> завершении. Проверка/пересчёт вынесены в `services/checklist_instance.py`:
> `compute_fill_window(shift, grace_minutes)` — чистая функция состояния окна
> (`fill_allowed`/`fill_deadline_at`), `_assert_fill_window_open` — гейт на входе
> мутирующих операций, `_reassert_fill_window_open` — повторная проверка
> непосредственно перед мутацией (аналог `_reassert_shift_active` для авто-финиша,
> но по границе окна, не только по терминальному `finished`). Ответы
> `GET .../checklists` и `.../checklists/{instance_id}` получили аддитивные
> `fill_allowed`/`fill_deadline_at` (`null` для активной смены и для закрытого
> окна) — клиент не считает окно по часам устройства. Отдельно
> `checklist_grace_minutes` денормализован (nullable, additive) и в
> `OrganizationResponse` (`GET /organizations`/`{id}`/`all`) — по тому же
> прецеденту, что и `overtime_request_days`: employee не имеет доступа к
> `/settings`, но диалог подтверждения завершения смены должен сказать, сколько
> времени останется на дозаполнение.
>
> **Отложенная финализация статусов.** Пока окно открыто, судьба обязательного
> чек-листа не решена: `finalize_shift_checklists` (терминальный перевод
> `pending`→`incomplete`) вызывается сразу только при `checklist_grace_minutes=0`.
> При окне >0 экземпляры на финише остаются `pending`, а
> `Shift.has_incomplete_required_checklists` заполняется **живым снимком**
> (`_has_live_incomplete_required`: есть ли обязательный экземпляр не в статусе
> `completed`) — общая точка входа `close_shift_checklists`
> (async)/`_close_shift_checklists_sync` (Celery). Каждая правка пункта/фото
> завершённой смены в течение окна пересчитывает этот флаг заново
> (`_refresh_live_incomplete_flag`), поэтому он становится `false` сразу после
> дозаполнения последнего обязательного пункта — без ожидания истечения окна.
> Терминальная фиксация по истечении окна — Celery Beat `tasks/shifts.py::
> finalize_expired_checklist_grace_periods` (см. «Фоновые задачи», каждые 60с):
> кандидаты — завершённые смены с ещё не финализированными (pending) обязательными
> экземплярами (частичный индекс `ix_checklist_instances_pending_required`),
> реально просроченные (`finished_at + checklist_grace_minutes <= now`)
> дозывают тот же `finalize_shift_checklists`. Решение через Celery Beat, а не
> расчёт на лету при каждом чтении, выбрано по аналогии с уже существующим
> авто-финишем смен: статус `ChecklistInstance` — не только read-модель (на
> нём завязаны фильтры реестра `checklist_reports` и `checklists_summary`), а
> держать его вечно пересчитываемым во всех читающих путях означало бы либо
> денормализовать проверку окна во все агрегаты разом, либо потерять
> терминальность `incomplete` вовсе; периодическая задача с идемпотентным
> предикатом (после конверсии `pending` не остаётся — кандидат сам выпадает из
> следующей выборки) даёт то же самое поведение малой кровью и без гонок с
> чтением. Побочный эффект: между истечением окна и следующим тиком (≤60с)
> отчёты видят ещё не финализированный `pending`, но это осознанно допустимый
> lag — «мигания» после конвергенции нет, значения не откатываются назад (ADR:
> `docs/decisions/004-checklist-grace-period-deferred-finalization.md`).

> **База знаний (knowledge_base).** Дерево разделов/страниц org с бесконечной вложенностью (`knowledge_nodes`, self-ref `parent_id`); контент страницы — массив блоков в JSONB (BLOCK SCHEMA `schema_version=1`: heading/paragraph/bulleted_list/numbered_list/quote/callout/divider/image/file/video(youtube)/table; `span` = inline rich-text). Только организационный режим. **ACL** (`knowledge_node_access`): правило `allow`/`deny` на роль или конкретного member; эффективный доступ employee к узлу считается обходом вверх по `parent_id` с приоритетом категорий — (1) персональное правило (member_user_id), (2) ролевое (role_id кастомной роли), (3) `all_members` на узле/предке, (4) deny по умолчанию; персональное всегда сильнее ролевого, внутри категории ближайший узел перебивает дальний (`services/knowledge._resolve_employee`, индекс ACL грузится одним проходом — без N+1). owner/admin/super_admin игнорируют ACL (полный доступ). Employee без эффективного allow видит узел как несуществующий (`404 KNOWLEDGE_NODE_NOT_FOUND`, не 403); дерево для employee отдаёт доступные узлы + разделы-предки как навигационные контейнеры (поле `all_members` опускается). **Файлы** грузятся через `POST /api/v1/files` (категория `knowledge_base`, admin/owner, 50 MB, image/*+pdf+OOXML docx/xlsx/pptx; OOXML — только без макросов: `vbaProject.bin`/`macroEnabled` в контейнере или битый архив → 415 `UNSUPPORTED_FILE_TYPE`; generic zip и легаси doc/xls/ppt запрещены) и привязываются к странице **через её `content`** (блоки image/file): на PATCH сервер диффит множества `file_id` в одной транзакции — новые валидирует (`knowledge_base`, та же org, не привязан к другой странице → иначе `400 KNOWLEDGE_FILE_INVALID`) и ставит `is_attached=true` + строку `knowledge_node_files` (`UNIQUE(file_id)` — один файл = одна страница, гонка двух страниц ловится конфликтом UNIQUE), исчезнувшие — `is_attached=false` + `delete_file` (объект S3 + строка `files`); добавления идут до удалений (необратимый S3-delete не теряется при откате). На чтении страницы блоки image/file обогащаются свежим presigned `url`/`url_expires_at` (батч-подпись, при сбое storage — `url=null` без 502; в хранимом `content` только `file_id`). Перемещение (`parent_id`) проверяет цикл подъёмом по предкам (`400 KNOWLEDGE_NODE_CYCLE`), чужой parent → `404`. **Privacy-критично:** `delete_node` (M5) собирает `file_id` всего поддерева и удаляет объекты S3 + строки `files` ДО каскадного `ON DELETE CASCADE` (иначе `cleanup_orphan_files` их не подберёт — они `is_attached=true`); при hard-delete org объекты S3 останутся — массовая чистка бакета вынесена в **общий DevOps-долг с `checklist_photos`**. Ошибки — `KnowledgeError` (`KNOWLEDGE_NODE_NOT_FOUND`/`KNOWLEDGE_NODE_CYCLE`/`KNOWLEDGE_FILE_INVALID`) + переиспользуемые `FORBIDDEN`/`ROLE_NOT_FOUND`/`MEMBER_NOT_FOUND`/`VALIDATION_ERROR`/`ORG_NOT_FOUND`.

> **Управленческие отчёты по чек-листам (`checklist_reports`).** Новых таблиц/колонок
> нет — оба инструмента считают состояние **на лету** по существующим
> `checklist_instances`/`checklist_instance_items` (флаг
> `shifts.has_incomplete_required_checklists` для этого не годится — он
> проставляется только на завершении смены, поэтому для активных/паузных смен
> всегда `false`). **(1)** `GET /organizations/{id}/shifts` получил query
> `checklists` (`none`/`all_completed`/`has_incomplete`/`required_incomplete`,
> невалидное значение → `400 INVALID_CHECKLIST_FILTER`) — фильтрация делается
> `OUTER JOIN` со сгруппированным по `shift_id` подзапросом ДО пагинации
> (`services/shift._checklists_summary_subquery`/`_checklists_filter_condition`),
> поэтому `total`/пагинация уже учитывают фильтр; комбинируется с
> `user_id`/`status`/`date_from`/`date_to` по И. **(2)** `ShiftResponse` получил
> additive nullable `checklists_summary` (`total`/`completed`/`required_total`/
> `required_incomplete`) — заполняется ТОЛЬКО в орг-эндпоинтах списка/детали смены
> одним агрегирующим GROUP BY на страницу
> (`services/checklist_instance.get_checklists_summary_for_shifts`, без N+1); в
> персональных эндпоинтах (`GET /shifts`, старт/пауза/финиш) остаётся `null`.
> **(3)** Новый реестр `GET /organizations/{id}/checklist-instances` — плоский
> список экземпляров чек-листов организации (только смены `is_deleted=false`,
> персональные смены никогда не попадают — структурно исключены `INNER JOIN` на
> `checklist_instances`) с фильтрами `user_id`/`template_id`/`type`/`status`/
> `state`/`is_required`/`work_location_id`/`date_from`/`date_to`, сортировкой
> (`shift_started_at` default/`completed_at`/`created_at`) и пагинацией.
> `state` (`completed`/`not_completed`) — агрегированный алиас над `status`;
> если передан `status`, `state` игнорируется. Строится одним join-запросом
> `checklist_instances → shifts → users → work_locations` (LEFT JOIN — снимок
> остаётся читаемым, даже если пользователь/точка позже исчезли) + отдельным
> агрегирующим запросом `items_summary`/`photos_count` по id-шникам страницы
> (`services/checklist_instance.list_org_checklist_instances`, переиспользует
> тот же подзапрос-хелпер, что и `GET /shifts/{id}/checklists`). `template_id`
> может быть `null` (шаблон удалён, `ON DELETE SET NULL`) — `name`/`type`
> экземпляра — снимок, строка остаётся читаемой. Права — owner/admin (тот же
> `ensure_admin_or_owner`, что у списка смен); деталь экземпляра переиспользует
> существующий `GET /shifts/{shift_id}/checklists/{instance_id}`, отдельного
> эндпоинта детали в реестре нет. Read-only (экспорт/редактирование — вне scope).

> **Штрафы в журнале смен (shift_penalties_column, 2026-12-09).** `ShiftResponse.penalties_summary` (`{count, total_minor, currency}` | `null`) — живые (`is_deleted=false`) штрафы с `shift_id` смены; смена без штрафов — нули. Заполняется только в `GET /organizations/{org_id}/shifts` и `.../shifts/{shift_id}` и только при `has_permission(..., "penalties", "view")` (super_admin — по общим правилам); без права и в персональных `/shifts` — `null`. Тарифный гейтинг (`fines`) не применяется: выписанные штрафы видны и после даунгрейда, показывать ли столбец — решает админка. Один агрегирующий запрос на страницу (`services/penalty.get_penalties_summary_for_shifts`), проверка права — один раз на запрос и только для обладателя профиля: полному администратору (owner/admin/super_admin — `ensure_permission` вернул True) она не нужна (`api/v1/organizations._penalties_summaries`). Снапшот `docs/openapi.json` сверяется тестом вместе с вложенными компонентами `ShiftResponse`, включая `ShiftPenaltiesSummary`. Сортировка и фильтр по штрафам — вне scope.

> **Сквозной доступ super_admin.** Все org-эндпоинты (`members`, `settings`, `locations`, `roles`, `checklist-*`, `shifts`, `stats`) пускают `super_admin`, даже если он не состоит в организации. Проверки прав вынесены в `services/common.py` (`ensure_owner` / `ensure_member` / `ensure_admin_or_owner`), и в каждой добавлена ветка super_admin. `GET /shifts` и `GET /organizations/{id}/shifts` дополнительно принимают `sort` (`started_at`/`finished_at`) и `order` (`asc`/`desc`).

> **Видимость владельца смены (orgrouted enrichment).** `ShiftResponse` несёт 4 nullable-поля `user_name` / `user_email` / `role` / `custom_role_name` (`default=None`). Они вычисляются на чтении (`services/shift.build_org_shift_identities`: имя/почта из `users`, роль/кастомная роль из `organization_members` — два batch-запроса без N+1, `custom_role` через `selectinload`) и наполняются ТОЛЬКО в орг-контексте: `GET /organizations/{id}/shifts` (список) и `GET /organizations/{id}/shifts/{shift_id}` (деталь). В персональном `GET /shifts` остаются `null` (сериализатор `_shift_to_response` без `identity`). Исключённый из org сотрудник: имя/почта сохраняются, `role`/`custom_role_name` = `null`. Деталь чужой org-смены строго проверяет `shift.organization_id == org_id` → иначе `404 SHIFT_NOT_FOUND` (персональные/чужие смены не раскрываются). Схема БД не меняется — денормализация в `shifts` отвергнута.

> **Привязка точки к смене (`shift_work_location`).** При старте орг-смены фиксируется `shifts.work_location_id` по матрице двух настроек org (`geo_check_enabled` × `require_work_location`): **гео вкл** — точка либо валидируется по явному выбору сотрудника, либо (если не выбрана) определяется сервером как ближайшая (см. `shift_start_location_choice` ниже; вне зон — прежний `403 GEO_CHECK_FAILED`); **гео выкл + require** — клиент обязан прислать `work_location_id` (нет → `422 WORK_LOCATION_REQUIRED`); **гео выкл + не require** — точка опциональна. Любой переданный id, не принадлежащий org (или с невалидным форматом), → `404 WORK_LOCATION_NOT_FOUND`. Точка ставится один раз на старте (паузы/возобновления её не меняют); логика — `services/shift._resolve_org_shift_start`. Персональные смены (`org_id=null`) точку не привязывают. `ShiftResponse` отдаёт additive nullable `work_location_id` + денормализованный `work_location {id, name, address}` (текущее значение точки, eager `selectinload(Shift.work_location)` во всех читающих смену запросах). Настройку `require_work_location` нельзя включить без точек (`409 WORK_LOCATION_REQUIRED_NO_LOCATIONS`); удаление последней точки гасит и `geo_check_enabled`, и `require_work_location` (симметрично). Помимо `OrganizationSettings*` (RBAC owner/admin) обе настройки `geo_check_enabled` и `require_work_location` **флэттятся в `OrganizationResponse` и `JoinResponse`** (`_org_to_response` / join, из `org.settings.* if org.settings else False`) — чтобы employee (без доступа к `/settings`) активировал обязательный выбор точки на клиенте. Разблокирует фильтр по точке в `payroll_detailed_report`.

> **Выбор точки при старте смены (`shift_start_location_choice`).** До этой фичи гео вкл всегда молча выбирал ближайшую совпавшую зону — присланный `work_location_id` игнорировался, а тай-брейк при равном расстоянии зависел от порядка выдачи БД (недетерминирован). Теперь: 1) **`work_location_id` передан** — точка валидируется (принадлежит org → иначе `404 WORK_LOCATION_NOT_FOUND`, тот же код, что и в ручном режиме; координаты внутри её радиуса → иначе новый `403 WORK_LOCATION_OUT_OF_RANGE` «Вы находитесь вне выбранной рабочей точки») и используется как есть — без этой проверки выбор точки сотрудником стал бы обходом геопроверки; 2) **`work_location_id` не передан** — прежнее поведение, ближайшая из совпавших зон. Новый эндпоинт `GET /organizations/{org_id}/work-locations/nearby` (`org_member`; owner/admin тоже допускаются) отдаёт `{items: [{id, name, address, latitude, longitude, radius_meters, distance_meters, is_nearest}], nearest_outside: {id, name, address, distance_meters, radius_meters} | null}` — точки организации, чей радиус захватывает переданные `latitude`/`longitude`, по возрастанию расстояния (`is_nearest=true` у первой); пустой `items` — штатный случай «вне всех зон», не ошибка; `nearest_outside` — ближайшая точка ВНЕ радиуса (для подсказки «до точки ~N м»), `null`, если у организации нет точек за пределами `items`. **Единый расчёт**: `services/work_location._sorted_org_locations` — общий Haversine + сортировка и для `nearby`, и для `resolve_nearest_work_location` (старт без явного выбора), и для `get_org_location_distance` (валидация явного выбора) — список, показанный сотруднику, не может разойтись с тем, что примет старт. **Детерминированный тай-брейк** (`_sort_key`): при равном `distance_meters` — меньший `created_at`, при равном `created_at` — меньший `id`; повторные вызовы дают тот же порядок. Путь эндпоинта намеренно `work-locations/nearby` (не `locations/nearby`) — отдельный файл/роутер `api/v1/work_locations_nearby.py` (тот же тег `work-locations`), а не второй роутер в `work_locations.py`: один роутер на файл (AGENTS.md), а сегмент пути отличается от существующего CRUD `.../locations` по контракту фичи. Схема БД не меняется, миграций нет.

> **Привязка чек-листов к рабочим точкам (`checklist_work_location`).** Шаблон
> чек-листа можно привязать к одной или нескольким точкам (`checklist_template_locations`,
> many-to-many, обе стороны `ON DELETE CASCADE`). Шаблон без привязок действует
> на любой точке (текущее поведение, не меняется); с привязками — только на них,
> причём фильтр `matches_location` применяется **единообразно ко всем каналам
> назначения**, включая `personal_add` (решение аналитика: точка сужает роль, а
> не дополняет её). Появился новый канал назначения: шаблон **без единой
> привязки к роли**, но с привязкой к точке, назначается **всем** сотрудникам
> организации (независимо от роли или её отсутствия) — реализовано как ещё
> один источник кандидатов внутри `_compute_effective` (`services/checklist_assignment.py`,
> `get_location_only_template_ids`), помечается тем же `source="role"` (новый
> enum-значение не вводилось). Фильтр по точке применяется **только** при
> создании экземпляров на старте смены (`services/checklist_instance.create_instances_for_shift`,
> по `shift.work_location_id`); смена без точки получает только шаблоны без
> привязок. Симметричные CRUD-эндпоинты пишут в одну таблицу с разных сторон:
> `PUT .../checklist-templates/{id}/locations` (со стороны шаблона) и
> `GET/PUT .../locations/{id}/checklist-templates` (со стороны точки, GET
> включает удалённые шаблоны с `is_deleted=true` — админ видит, что привязка
> существует). `GET .../members/{id}/checklists` получил additive `location_ids`
> на каждом элементе и опциональный query `work_location_id`: без параметра —
> весь `by_assignment` набор без фильтра (обратная совместимость), с параметром —
> ровно то, что сотрудник получил бы, открыв смену на этой точке (валидация
> принадлежности точки org → `404 WORK_LOCATION_NOT_FOUND`). Удаление точки
> каскадно снимает привязки; шаблон, оставшийся без привязок, снова действует
> везде (принято как есть, без запрета удаления). Миграция создаёт пустую
> таблицу без бэкфилла — нулевое изменение поведения на проде в момент выката.
> Ошибки — `ChecklistError` (`WORK_LOCATION_NOT_FOUND`/`INVALID_LOCATION`/`INVALID_TEMPLATE`,
> `TEMPLATE_NOT_FOUND` переиспользуется).

> **Графики работы, авто-финиш по графику, переработки (`work_schedules`).** Организация получает часовой пояс (`organizations.timezone`, IANA, default `Europe/Moscow`, валидация `zoneinfo` → `400 INVALID_TIMEZONE`). **Графики** (`work_schedules`) — интервал внутри суток (`start_time`/`end_time`, `Time` без tz, локальное время организации); `end_time < start_time` — ночной график через полночь (`crosses_midnight`/`duration_minutes` — вычисляемые Python-свойства модели, не колонки). Назначение — калька модели чек-листов (роль/точка/личный override), с одним отличием (**R1**): график **без единой привязки действует на ВСЕХ** сотрудников (у чек-листов такой шаблон не выдаётся никому) — реализовано как отдельный канал `global_ids` в `_compute_effective_schedules` (`services/work_schedule.py`), наряду с `location_only_ids` (нет ролей, есть точки — на всех этой точки) и `role_ids`; фильтр по точке (`matches_location`, переиспользуется из `checklist_location.py`) применяется **после**, ко всем каналам одинаково, включая `personal_add`; приоритет — `remove` > назначение > `add`. **Расчёт планового окна** (**R2**, `compute_scheduled_window`) — по `started_at`, таймзоне организации и графику: три кандидата (вчера/сегодня/завтра по локальной дате начала), длительность прибавляется к наивному локальному времени ДО перевода в UTC — так через `ZoneInfo.astimezone(UTC)` корректно учитывается переход на летнее/зимнее время (реальная UTC-длительность ночного графика на переходе может быть на час короче/длиннее номинальной). Выбор кандидата — сначала тот, что СОДЕРЖИТ `started_at` (`start <= started_at <= end`), и только если такого нет — ближайшее будущее окно по расстоянию до начала (фикс 2026-09-03: раньше выбор всегда шёл по минимальному расстоянию до начала, из-за чего графики длиннее ~12ч от начала во второй половине суток получали завтрашнее окно вместо текущего). **Старт org-смены** (**R3**, `_resolve_org_shift_schedule`) — после резолва точки: переданный `work_schedule_id` обязан быть в эффективном наборе (иначе `403 SCHEDULE_NOT_AVAILABLE`; отсутствует в org вовсе → `404 SCHEDULE_NOT_FOUND`); без явного выбора — 1 доступный подставляется автоматически, 0 или >1 требуют `require_schedule=false` (иначе `422 SCHEDULE_REQUIRED`) для старта без графика. Персональные смены (`organization_id is null`) графики **не применяют** вообще — все `scheduled_*` всегда `null`. **Авто-завершение** (**R4**) полностью переписано: раньше — Celery каждые 5 мин по `started_at + auto_finish_hours` (глобальному/органному) для ЛЮБЫХ смен, теперь — раз в **60 сек** по частичному индексу `ix_shifts_scheduled_end_at` (`WHERE status IN ('active','paused')`) строго для org-смен с `scheduled_end_at <= now()` и `auto_finish_by_schedule=true` (запись настроек отсутствует → считаем `true`); `finished_at = scheduled_end_at` (не момент срабатывания), `finish_reason=auto_schedule`, аудит `shift.auto_finish` с `work_schedule_id`/`schedule_name` в `summary`. **Персональные смены больше не авто-завершаются вообще** — глобальная настройка `default_auto_finish_hours` убрана из `core/config.py`. Inline safety-net в `start_shift` (`_auto_finish_stale_for_user`) переписан на ту же логику **и теперь тоже пишет аудит** (расхождение с фоновой задачей устранено). **Опоздание** (**R5**, `compute_late_seconds`) — не хранится, считается на лету: `max(0, started_at − scheduled_start_at − late_tolerance_minutes)`; `null` для смен без графика. **Переработка** (**R6**, `shift_overtime_requests`, `services/overtime.py`): сотрудник подаёт заявку на завершённой смене с графиком, где факт ≤ план (иначе `409 OVERTIME_NOT_APPLICABLE`), в течение `overtime_request_days` от `finished_at` (иначе `400 OVERTIME_PERIOD_EXPIRED`); максимум одна `pending`/`approved` заявка на смену (частичный уникальный индекс + повторная проверка на `IntegrityError` — закрывает гонку двух параллельных `POST`); после `rejected` можно подать заново; отозвать можно только `pending` (`DELETE`, 200 с конвертом `{data:null}` — не 204, чтобы не ломать контракт `{data,error}`); owner/admin согласует/отклоняет (`PATCH .../overtime-requests/{id}`), повторное рассмотрение → `409 OVERTIME_ALREADY_REVIEWED`; `ShiftResponse.overtime` показывает **последнюю** (по `created_at`) заявку смены независимо от статуса (в т.ч. `rejected` — с причиной отказа). `overtime_request_days` дополнительно **флэттится в `OrganizationResponse`** (`GET /organizations/{id}` и список организаций; `_org_to_response`, из `org.settings.overtime_request_days if org.settings else DEFAULT_OVERTIME_REQUEST_DAYS`, тот же паттерн, что и `geo_check_enabled`/`require_work_location`) — read-only, чтобы employee (без доступа к `/settings`) мог скрыть кнопку «Добавить переработку» после истечения срока, не дожидаясь `400 OVERTIME_PERIOD_EXPIRED`; редактируется по-прежнему только через `PATCH .../settings`. **Смена графика администратором** (**R7**, `change_shift_schedule`) — `scheduled_*` пересчитываются от неизменного `started_at`; `finished_at` завершённой смены не трогается никогда; новый график может быть архивным (проверка «доступен ли сотруднику» не выполняется — админ вправе назначить любой график org); `work_schedule_id=null` снимает график и отключает авто-завершение для смены; аудит `shift.schedule_change` с `old_schedule_id`/`new_schedule_id`/пересчитанным окном. **План/факт в зарплате** (**R8**, `services/payroll.py`) — additive: `overtime_seconds` (сумма `approved`), `paid_seconds = worked + overtime` (по нему `gross` для `hourly`; `per_shift` игнорирует переработку — план=факт, дельта 0), `planned_seconds`/`planned_amount_minor` (окно графика × ставку на `started_at`; без графика — план = факт), `delta_amount_minor = gross − planned`, `late_count`/`late_seconds_total`; округление плана — тем же правилом, что и факта (half-up на каждой смене, ADR-005 — суммы бьются на всех уровнях, включая между `granularity=none` и детальным режимом). Новые эндпоинты — `work-schedules` CRUD+назначения, `my-schedules`/`members/{id}/schedules` (эффективный набор), `shifts/{id}/schedule` (R7), `shifts/{id}/overtime` (создание/отзыв), `overtime-requests` (реестр+рассмотрение); списки org-смен получили `only_late`/`work_schedule_id`/`has_overtime`. **Решения на неоднозначностях ТЗ:** (1) `ShiftResponse.overtime` — последняя заявка по `created_at`, а не только активная (иначе `rejected` без ре-подачи была бы невидима сотруднику); (2) `DELETE .../overtime` — 200 `{data:null}`, не буквальный 204 (проект нигде не возвращает пустое тело без конверта); (3) реестр `overtime-requests.user` отдаёт `user_name`+`display_name` раздельно (как везде в проекте, `member_display_name`), а не предварительно склеенную строку из примера ТЗ; (4) `PATCH /organizations/{id}` — `name` стал опциональным (exclude_unset), чтобы можно было патчить только `timezone`, не перечитывая текущее имя; обратная совместимость не нарушена (передача только `name` работает как раньше); (5) `WorkScheduleMemberOverride`/`ShiftFinishReason`/`OvertimeRequestStatus` — нативные PostgreSQL enum (как `OverrideType`/`ShiftStatus`), не `native_enum=False` — по инструкции ТЗ «как остальные enum проекта»; (6) `matches_location` и `_get_org_location` переиспользуются напрямую из `checklist_location.py` (не копия) — идентичная логика, риск расхождения исключён. Миграция `f2a3b4c5d6e7`.

> **CORS.** Подключён `CORSMiddleware` (`main.py`), источники — из `Settings.cors_origins` (env `CORS_ORIGINS`, CSV; пусто = выключено). Нужен браузерным клиентам: админке `smenka_admin` и веб-версии мобилки (`flutter build web`). `allow_credentials=False` — клиенты шлют JWT в заголовке `Authorization`, не в cookie (переход на httpOnly-cookie + CSRF — отдельная задача); `allow_methods`/`allow_headers=["*"]`.

> **Ставки и зарплата (payroll).** История ставок — источник истины: строка `organization_member_rates` действует с `effective_from`, прошлые записи не перезаписываются (новая ставка «с даты» = POST новой строки; PATCH — только исправление опечаток). Для каждой завершённой смены берётся ставка с максимальным `effective_from <= shift.started_at`; смены без ставки → `unpaid_seconds`/`unpaid_shifts_count`/`has_missing_rate` и не входят в `gross_amount_minor`. Деньги — целые копейки: округление half-up до копейки — атомарно на каждой смене (ADR-005, заменяет прежнее «один раз на итог сотрудника»; `_shift_amount_minor`), `totals.gross` = сумма уже округлённых сумм по сменам. Расчёты не кэшируются. `MemberResponse.current_rate` (additive nullable) — действующая ставка `max(effective_from) <= now`, заполняется **только** для owner/admin/super_admin (для employee всегда null — приватность зарплат). Owner != member (ADR-001): в payroll-отчёте не фигурирует, `my-earnings` отвечает ему 403. Ошибки: `MEMBER_NOT_FOUND`/`RATE_NOT_FOUND` (404), `RATE_EFFECTIVE_FROM_TAKEN` (409, дубль по `UNIQUE (member_id, effective_from)` — закрывает и гонку), `INVALID_DATE_RANGE` (400, согласовано с date_filters).

> **Детальный отчёт + экспорт (`payroll_detailed_report`).** Аддитивное расширение `GET …/payroll` (новых таблиц/полей нет). Опц. query: `granularity` (`none｜day｜week｜month`, default `none`), `user_ids`/`location_ids` (повтор или CSV uuid; `location_ids=none` — смены без точки, чужие точки → `422 VALIDATION_ERROR`; штрафы и ручные начисления при `location_ids` сужаются по точке привязанной смены `shift_id → shifts.work_location_id` (удалённость смены не важна), записи без смены/по смене без точки — только при `none`; без фильтра — все записи периода, `payroll_location_filter_extras`), `tz` (IANA, нарезка корзин; битая → `422`), `only_missing_rate` (bool). При `granularity != none` к каждому `items[]` добавляется `breakdown[]` (корзины с ненулевым числом смен, `bucket_start` ASC) и top-level эхо `granularity`/`tz`; при `none` форма ответа прежняя (полей нет), а сами суммы совпадают с детальным режимом (см. ниже). **Округление — атомарно на каждой смене** (ADR-005, замена ADR-002 — см. статус в `docs/decisions/002-payroll-daily-rounding.md`): `breakdown[]`/корзины week-month/итог сотрудника/`totals`/режим `none` — все суммы уже округлённых половин-вверх сумм по сменам (смена→день→корзина→сотрудник→totals — всё «бьётся» на всех уровнях, включая между `none` и `day|week|month` одного периода). Корзина по `started_at` в `tz`; фильтр периода — по UTC до нарезки. `GET …/payroll/export` отдаёт `.xlsx` (`openpyxl`, не конверт `{data,error}`; ошибки до файла — конвертом): лист «Сводка» (агрегат+ИТОГО), «Детализация» (сотрудник×корзина), часы/деньги числами для суммирования в Excel; `format` — enum (`xlsx`), default `granularity=day`. Логика — `services/payroll.get_org_payroll`/`export_org_payroll`/`_build_breakdown`/`_build_payroll_xlsx`.

> **Штрафы (`fines`).** Owner/admin назначает сотруднику штраф фиксированной суммой (копейки, `amount_minor > 0`, всегда RUB) — из **шаблона организации** (`organization_penalty_templates`) или кастомный. Паттерн «шаблон → снимок» как у checklist: `reason`/`amount_minor`/`currency` копируются в `penalties` на момент создания; частичное переопределение тела допускается (`reason` из шаблона, `amount` свой и наоборот); правка/soft-delete шаблона выданные штрафы не меняет (`template_id` → SET NULL при физ. удалении, снимок сохраняется). Ответ `PenaltyResponse` несёт имя сотрудника (`user_name`/`display_name`) и назначившего (`created_by_name`, `penalties_list`; `"Unknown"`, если пользователь не найден) — один batch-запрос к `users` на страницу, без N+1. `occurred_at`: при `shift_id` по умолчанию `= shift.started_at`, иначе обязателен (`422 VALIDATION_ERROR`); по нему штраф попадает в период зарплаты (`[date_from, date_to]`, `date_to` включ., UTC). Снятие штрафа и удаление шаблона — **soft-delete** (`is_deleted=true`, у штрафа фиксируются `deleted_by_user_id`/`deleted_at`; снимает любой owner/admin, не только автор); все читающие запросы фильтруют `is_deleted=false`, повторная операция над снятым → `404 PENALTY_NOT_FOUND`/`PENALTY_TEMPLATE_NOT_FOUND`. Валидации при назначении: member принадлежит org (иначе `404 MEMBER_NOT_FOUND`; **owner != member** ⇒ оштрафовать owner нельзя), shift принадлежит этому member+org и `is_deleted=false` (иначе `404 SHIFT_NOT_FOUND`), шаблон активен и в org (иначе `404 PENALTY_TEMPLATE_NOT_FOUND`). **Интеграция в payroll/my-earnings/export — additive**: новый query `include_penalties` (bool, default `true`) у `GET …/payroll` и `…/payroll/export`; в каждый `items[]` и `totals` добавлены `penalty_amount_minor`/`penalties_count`/`net_amount_minor` (`net = gross − penalty`, **может быть < 0**, не обрезается). Штраф учитывается независимо от ставки (даже при `gross=0`); сотрудник только со штрафами (без завершённых смен) **всё равно попадает в `items`** (union по member→user), иначе штраф «потерялся бы»; при `include_penalties=false` penalty-поля = 0, `net=gross`, union не делается. `my-earnings` учитывает свои штрафы всегда (флага нет). В `.xlsx` добавлены колонки «Штраф, ₽»/«К выплате, ₽» («Сводка» — по сотруднику, «Детализация» — период-уровень, Штраф=0/К выплате=Начислено по корзине). Логика — `services/penalty.py` (+ `fetch_report_penalties` (с payroll_breakdown — строки отчёта вместо прежнего `aggregate_penalties_by_user`)/`aggregate_member_penalties` для payroll). `shifts.is_deleted` — отдельное требование заказчика (soft-delete смен), фильтруется во всех читающих запросах по сменам; пишущего эндпоинта удаления смены в этой фиче нет (заготовка). **Уведомления сотруднику (`penalty_notifications`):** назначение, фактическая правка (изменилось хоть одно из `amount_minor`/`currency`/`reason`/`occurred_at`/`shift_id`/`comment`), снятие и восстановление штрафа создают `penalty_changed` сотруднику штрафа (`member.user_id`) с `organization_id` штрафа в той же транзакции (`_notify_penalty_changed`, без `commit`); `body` — «<reason> — <сумма>» (`utils/money.format_money`), `payload` — `{penalty_id, action, amount_minor, currency, occurred_at}`, ключи фиксированы (их читает mobile). Push — общий механизм `web_push`, тег `penalty_changed:<notification_id>`. Уведомлений админам/владельцу нет.

> **Имя участника в организации (`member_display_name`).** Одна колонка `organization_members.display_name` (VARCHAR(100) NULL) — принадлежит связке user↔org, не пользователю: один и тот же человек в разных организациях может иметь разные `display_name`. `NULL` = не задано, везде используется настоящее `users.name`. Уникальность не требуется (два одинаковых `display_name` в одной org — не ошибка). Owner не является member (ADR-001) ⇒ у владельца `display_name` нет. **Запись/сброс** — `PATCH /organizations/{org_id}/members/{member_user_id}` (`{"display_name": "..." | null}`), owner/admin/super_admin (тот же `ensure_admin_or_owner`, что и у прочих управляющих операций над участниками); employee — `403 FORBIDDEN`, в т.ч. попытка переименовать самого себя (управленческий атрибут, не самообслуживание). Нормализация на сервере (`services/organization.normalize_display_name`): trim по краям, внутренние `\n`/`\r`/`\t` → пробел; пустая строка/только пробелы после нормализации → `NULL` (сброс); длина 1–100, иначе `400 INVALID_DISPLAY_NAME`; прочие управляющие символы — та же ошибка. Каждое изменение пишет аудит-запись `member.display_name_update` (`summary`: `user_id`/`old_display_name`/`new_display_name`). **Поле — additive и только для чтения в остальных эндпоинтах**: `display_name: string | null` добавлено РЯДОМ с существующим `user_name` (который продолжает быть настоящим именем и НЕ переименован/не удалён — обратная совместимость мобильных билдов) в `MemberResponse`, `ShiftResponse` (только орг-контекст, `ShiftIdentity.display_name`/`build_org_shift_identities`), `OrgChecklistInstanceResponse` (реестр чек-листов, outerjoin `OrganizationMember` в общем запросе), `PenaltyResponse` (список и деталь), `PayrollItemResponse` (обе проекции — агрегат и с `breakdown`, наследуется `PayrollDetailedItem`), `EmployeeStatsResponse` (`per_employee` статистики). Везде заполняется тем же batch-запросом/join, что уже достаёт имя/роль участника — без N+1. В персональных (не орг-) эндпоинтах поле не появляется.

> **Фильтры диапазона дат (date_filters).** Оба stats-эндпоинта принимают ровно один источник окна: пресет `period` (`day`/`week`/`month`, поведение не менялось) ЛИБО кастомный диапазон `date_from`/`date_to` (включительно по `Shift.started_at`, допускается открытый диапазон). Ошибки: `MISSING_STATS_RANGE` → `AMBIGUOUS_STATS_RANGE` → `INVALID_PERIOD` → `INVALID_DATE_RANGE` (этот порядок). В ответах stats добавлены `range_from`/`range_to` (фактически применённое окно), `period` стал nullable. Списочные эндпоинты смен получили валидацию `INVALID_DATE_RANGE`. Все границы нормализуются `services/shift.ensure_utc` (naive → UTC, aware → приведение к UTC) и в фильтрах, и в эхо-полях.

> **Усиление безопасности (security_hardening).** Три класса защит. **(1) Rate-limit** (slowapi, `core/rate_limit.py`) на `register`/`verify`/`resend-code`/`login` — ключ = IP клиента (`utils/request.get_client_ip`, первый из `X-Forwarded-For` за Caddy). Хранилище счётчиков — Redis (`rate_limit_storage_uri`||`redis_url`; в тестах `memory://`), пороги из ENV (`*_RATE_LIMIT`). Превышение → `429 RATE_LIMIT_EXCEEDED` в конверте `{data,error}` + `Retry-After`. Лимитер выключаем флагом `rate_limit_enabled`. **(2) Счётчик попыток кода**: `verification_codes.attempts` атомарно (`UPDATE attempts = attempts+1`, commit до отдачи ошибки) растёт на каждый неверный `verify`; при `>= max_code_attempts` (5) код «сожжён» → `429 TOO_MANY_CODE_ATTEMPTS`, нужен `resend-code`. **(3) Блокировка аккаунта** (`services/lockout.py`, Redis-ключ `login_fail:{email}` с TTL = окно): после `max_login_failures` (10) неудач — `423 ACCOUNT_LOCKED` на `account_lockout_minutes` (15) независимо от верности пароля; успех сбрасывает счётчик. Блокировка по email одинаково для существующего/несуществующего email (без enumeration-оракула); per-IP rate-limit ловит распределённый перебор. **Sentry** (`core/sentry.py`) включается только при `SENTRY_DSN` (иначе no-op; dev/CI/тесты без сети), `send_default_pii=False`, `max_request_body_size="never"`, `event_scrubber=EventScrubber(recursive=True)` с `DEFAULT_DENYLIST` + `parameters`/`params`/`push_token`. Необработанные 500 в норме перехватывает `try/except` внутри `logging_middleware` (`main.py`) — лог `unhandled_exception` через structlog (repr) + `capture_exception`, клиенту тот же конверт `{data:null, error:{code:"ERROR"}}` (доменные ошибки и `RequestValidationError` идут своими хендлерами и в Sentry не шлются). Перехват вынесен из `@app.exception_handler(Exception)` в middleware не просто так: Starlette кладёт обработчик голого `Exception` в `ServerErrorMiddleware` — самый внешний слой стека, снаружи `CORSMiddleware` — и ответ оттуда не получает `Access-Control-Allow-Origin` (браузер превращает такой 500 в «Failed to fetch»/«Load failed» вместо показа кода ошибки; bug на проде 2026-09-07…13). `logging_middleware` добавлен ДО `CORSMiddleware` и потому оказывается внутри него — построенный в try/except JSONResponse получает CORS-заголовки как обычный ответ. `@app.exception_handler(Exception)` остаётся зарегистрированным как страховка на случай исключения выше по стеку самого `logging_middleware` (например, в `CORSMiddleware`) — событие и Sentry не теряются, но CORS-заголовков в этом крайнем случае не будет. **Аудит** пишется в той же транзакции, что и действие (см. `services/audit.py`, ниже).

> **Аудит действий (audit_logs).** Запись создаётся из endpoint-слоя ПОСЛЕ успешного сервисного вызова и ДО `session.commit()` — один commit, аудит не расходится с фактом. Покрытие: `org.update/delete/invite_rotate`, `member.join/remove/role_update`, `settings.update`, `location.create/update/delete`, `shift.finish` (actor = инициатор, IP из запроса), а также системные `shift.auto_finish`/`pause.auto_finish` из Celery (`record_sync`, `actor_user_id = null`). `summary` — ключевые поля без секретов (инвайт-код и токены не пишутся). Чтение — только `GET /organizations/{id}/audit-logs` (owner/admin, `created_at DESC`, фильтры `action`/`actor_user_id`/`date_from`/`date_to` с `date_to` включительно, пагинация limit≤200); `actor_name` подмешивается batch-запросом по `users` (или «Система» при null-акторе). Записи неизменяемы и не удаляются через API.

> **Вход через Google/Apple (oauth_login).** Верификация id-токена — JWKS + RS256 (`services/oauth_tokens.py`, поверх `PyJWT`+`httpx`; до pyjwt_migration 2026-12-09 — `python-jose`; ключ из JWK — `jwt.PyJWK(jwk, algorithm="RS256")`, собственный async-кэш JWKS, не `PyJWKClient`): подпись по `kid` из заголовка, `iss`/`aud`/`exp`/`iat` — всё проверяет PyJWT в одном `decode` (`issuer=` множество допустимых iss, `options.require = exp/iat/iss/aud/sub`, `leeway` 10 с). **Изменения поведения с pyjwt_migration (2026-12-09):** (а) `at_hash` не сверяется — клиент присылает только id_token, python-jose токены с `at_hash` отклонял; (б) `aud` обязателен — python-jose при отсутствии `aud` пропускал проверку аудитории; (в) отсутствие любого из `exp`/`iat`/`iss`/`aud`/`sub` — отказ; (г) `iat` в будущем сверх допуска — отказ (python-jose проверял только, что это целое); (д) допуск по часам 10 с для `exp`/`nbf`/`iat` (раньше 0) — страховка от джиттера при NTP-синхронизированных часах; (е) `email_verified` нормализуется (`_normalize_email_verified`): `True`/`"true"` → `True`, `False`/`"false"` → `False`, иное → `None` — Apple присылает строки, и до исправления `"false"` проходило проверку `is False`. Все отказы — прежний `400 INVALID_OAUTH_TOKEN`, тексты для неверного/отсутствующего `iss` и отсутствующего `sub` сохранены; `aud` сверяется с `client_id`, настроенным в `oauth_provider_settings` для присланной пары provider×client_type (не ENV — редактирует только super_admin через `PUT /admin/oauth-providers/...`). JWKS кэшируется in-memory с TTL 1ч; при неизвестном `kid` кэш **форсированно рефетчится один раз** перед отказом (иначе легитимные токены, подписанные только что ротированным ключом провайдера, отклонялись бы до истечения TTL). Единая логика поиска/создания пользователя (`services/oauth.py._link_or_register_user`, три ветки): (1) есть `oauth_identities` по `(provider, sub)` → вход; (2) иначе поиск `users` по `lower(email) = lower(token_email)` **из проверенного id-токена** — один совпавший → автолинк без доп. подтверждения (`is_verified` выставляется `true`) — **только если `email_verified is True`** (с 2026-12-09; иначе `400 OAUTH_EMAIL_NOT_VERIFIED`, привязка не создаётся; явный `false` отсекается ещё на проверке токена), больше одного → `500 OAUTH_LINK_AMBIGUOUS` (легаси case-дубли), ноль → регистрация нового `User(password_hash=null, is_verified=true)`. Токены выдаются тем же механизмом, что и `/auth/login` (`create_access_token` + `_create_refresh_token_db`). Для Apple, у которой email/name приходят от провайдера только при самой первой авторизации, тело запроса `email`/`name` используется **только** как fallback-имя нового аккаунта — identity-матчинг (поиск/линковка) всегда идёт по `claims.email` из подписанного токена, никогда по значению из тела запроса (в первой версии реализации была уязвимость: непроверенный body-email использовался для автолинка, что давало захват чужого аккаунта при повторном Apple-входе без email в токене — поймано и исправлено на ревью до мерджа). `GET /auth/oauth/config` отдаёт фронтам `{google, apple}` (`client_id`+`enabled` либо `null`) — фронты обязаны скрывать кнопку при `null`/`enabled=false`; для Apple на Android читается конфигурация `(apple, web)` (нативного Apple SDK на Android нет). Ошибки — переиспользуют `AuthError` (`INVALID_OAUTH_TOKEN`/`OAUTH_EMAIL_NOT_VERIFIED`/`OAUTH_PROVIDER_UNAVAILABLE`/`OAUTH_LINK_AMBIGUOUS`/`OAUTH_PROVIDER_NOT_CONFIGURED`) и `AdminError` (`VALIDATION_ERROR` — недопустимая комбинация provider/client_type). **Вне scope:** отвязка провайдера, server-side revoke через Apple/Google token endpoints, эндпоинт-редирект для Apple-входа на Android (`apple/android-callback`) — обнаружен мобильным треком как отдельная потребность, не описан в ТЗ, требует отдельного решения аналитика.

> **Автопривязка к неподтверждённому аккаунту (`oauth_unverified_link`, 2026-12-09, безопасность).** Сценарий захвата: посторонний регистрируется (`POST /auth/register`) на чужой email со своим паролем и не подтверждает его; владелец почты входит через Google/Apple с `email_verified=true`, автопривязка ставит `is_verified=true` — и пароль постороннего начинал работать. Теперь при автопривязке к пользователю с `is_verified=false` (`services/oauth._drop_pre_verification_credentials`, в той же транзакции, что и привязка): `password_hash = NULL` (колонка уже nullable, `login` для `NULL` отвечает тем же `401 INVALID_CREDENTIALS`, что на неверный пароль, — как у OAuth-only пользователей; хеш-маркер не нужен, миграции нет), коды подтверждения email удаляются (как после `verify_email`), все неотозванные refresh-токены отзываются (`auth.revoke_all_refresh_tokens`, общий со сбросом пароля сотрудника), имя регистранта заменяется именем от провайдера (`claims.name` → имя из запроса → «Пользователь»), после flush в лог — `oauth_link_unverified_user_credentials_dropped` (`user_id`, без email). Аудит-лог для OAuth-привязок не пишется и не вводился (ТЗ: «не вводить новый механизм»). Привязка к подтверждённому пользователю — без изменений (пароль, сессии сохраняются). **Самостоятельного сброса/смены пароля в API нет** (`/auth/*` — только register/verify/resend-code/login/refresh/logout/oauth; `member_account.reset_password` — только для учёток, заведённых организацией): владелец почты входит через провайдера; пароль для такого аккаунта задать сейчас нельзя — отдельная задача, если понадобится. **Расширение по ревью (2026-12-09):** (1) автопривязка к учётке, заведённой организацией (`created_by_org_id IS NOT NULL` — `is_verified=true` без подтверждения почты владельцем), запрещена: `409 OAUTH_LINK_ORG_MANAGED` «Эта почта привязана к учётке, которую создала организация. Войдите по логину и паролю, которые выдала организация.» (проверка после `email_verified`, чтобы не раскрывать происхождение учётки без подтверждённой почты); вход по уже привязанному `sub` не затронут. (2) Email без учёта регистра: регистрация, `create_member` и регистрация через OAuth пишут `normalize_email` (strip + lower), занятость и поиск — по `lower(email)`, гонка двух регистраций — `409 EMAIL_TAKEN` вместо 500; дубли по регистру невозможны (`uq_users_email_lower`), ветка `OAUTH_LINK_AMBIGUOUS` осталась защитой. `oauth_identities.email` хранит значение провайдера как есть (для поиска не используется). (3) `core/config._guard_production_email`: при `APP_ENV=production` без настроенной отправки писем (`email_enabled=false`) приложение не стартует — иначе код подтверждения вернулся бы в ответе регистрации.

> **Отправка кодов подтверждения по email (smtp_email, транспорт SendPulse).** Третий транспорт подряд (Яндекс-SMTP → Loops → SendPulse — оба предыдущих отвалились не по нашей вине: антиспам свежего Яндекс-ящика, затем блокировка нашего прод-IP на стороне Cloudflare перед Loops), поэтому граница явно **сменная**: `services/email_provider.py` объявляет протокол `EmailProvider` (один метод `send_verification_code`) и исключение `EmailDeliveryError`; `services/email.py` — стабильный вызывающий код (`deliver_verification_code`, не знает деталей провайдера) + реестр `_PROVIDERS: dict[str, Callable[[Settings], EmailProvider]]`, выбор по `settings.email_provider`; `services/email_sendpulse.py` — единственная сегодня реализация. Следующий переезд — новый файл `email_<provider>.py` + одна строка в `_PROVIDERS`, без правок `deliver_verification_code` и её вызывающих. Флаг включения — `email_enabled` (`email_provider == "sendpulse"` И заполнены `sendpulse_api_key`/`sendpulse_from_email`; `email_provider == "none"` либо пустые креды — выключено): **выключен** (dev/CI/тесты) — письмо не шлётся, код как раньше возвращается в ответе `register`/`resend-code` и пишется в лог (`verification_code_generated`/`_resent`); **включён** (прод) — код уходит ТОЛЬКО письмом, в ответе `verification_code=null`, в логи код не пишется (`auth._log_code` опускает поле `code` при `email_enabled`). Поле `verification_code` в схемах остаётся **nullable** (обратная совместимость со старыми мобильными билдами — не удаляется).
>
> **SendPulse (`services/email_sendpulse.py`).** Аутентификация — **статический API-ключ** (`sendpulse_api_key`, формат `sp_apikey_<64 hex>`, выдаётся в личном кабинете SendPulse), передаётся напрямую в заголовке `Authorization: Bearer <ключ>` на каждый запрос; обмена на access-токен нет (изначальная реализация предполагала OAuth `client_credentials` — предположение не подтвердилось, SendPulse фактически выдал самодостаточный ключ). **Подтверждено живым запросом с прод-сервера** 2026-08-27: `GET /smtp/senders` с этим заголовком → 200; неверный ключ → 401; запрос с IP вне White List ключа → 403 `{"error":"IP address is not allowed"}`. Отправка — `POST https://api.sendpulse.com/smtp/emails` с `Authorization: Bearer {sendpulse_api_key}`, телом `{email: {html, text, subject, from: {name, email}, to: [{email}]}}`, где `html` — HTML письма, закодированный в **base64** (обязательное требование SendPulse API). Успех — только HTTP 200 и `{"result": true}`; всё остальное (не-2xx, `result:false`, таймаут/сетевая ошибка) — `EmailDeliveryError`. Статус **403 разбирается отдельно**: у ключа включено ограничение по IP (White List) в личном кабинете SendPulse, поэтому сообщение `EmailDeliveryError` явно называет причину («IP-адрес сервера не в белом списке API-ключа») — при смене IP прод-сервера отправка встанет, и без явного текста диагностика ушла бы в часы. Доставка вызывается из endpoint-слоя **после `session.commit()`**: пользователь/код уже сохранены, поэтому сбой SendPulse не теряет регистрацию — `email.deliver_verification_code` ловит `EmailDeliveryError`, логирует (`repr(exc)`, без ключа/кода) и поднимает `AuthError("EMAIL_SEND_FAILED", 502)`; пользователь повторяет через `resend-code`. Env: `EMAIL_PROVIDER`/`SENDPULSE_API_KEY`/`SENDPULSE_FROM_EMAIL`/`SENDPULSE_FROM_NAME`/`SENDPULSE_TIMEOUT_SECONDS`.
>
> **Шаблон письма (`services/email_template.py`).** В отличие от Loops (шаблон жил в вебе провайдера, адресовался по `transactionalId`), у SendPulse HTML едет в теле запроса — поэтому шаблон переехал **в репозиторий**: исходник вёрстки `docs/email-templates/verification-code/index.mjml` (правки вносить там, пересобирать `npx mjml`), собранный HTML — `src/app/services/templates/verification_code_email.html` (логотип встроен как `data:image/png;base64,...`, письмо не зависит от внешнего хостинга картинки). Подстановка кода/TTL — простая замена строковых плейсхолдеров `__VERIFICATION_CODE__`/`__VERIFICATION_TTL_MINUTES__` (не `str.format` — в CSS `<mj-style>` шаблона фигурные скобки). Вёрстка не менялась, только перенесена из веб-панели провайдера в код.

> **Личные настройки (`table_column_settings`).** Хранилище непрозрачных JSON-значений по строковому ключу за пользователем (`user_preferences`): сервер не знает, что такое «таблица» и «столбец», — админка кладёт туда раскладку столбцов (`admin.table.<resource>`), позже может писать и мобилка (`mobile.*`; пространство имён — соглашение клиентов, сервер его не проверяет). Ключ — `^[a-z0-9][a-z0-9._-]{0,119}$` (валидация `Path(pattern=...)`), значение — только JSON-объект (`PreferenceUpdate.value: dict`), не больше 8192 байт в компактной сериализации UTF-8 (`json.dumps(..., ensure_ascii=False, separators=(",", ":"), allow_nan=False)`, `schemas/user_preference.serialized_size`); вложенность не больше 32 уровней (сам `value` — уровень 1, каждый объект/массив +1) — без ограничения значение глубже ~255 уровней сохранялось, но не сериализовалось pydantic-core в ответ и ломало все последующие `GET` пользователя; нулевой символ `\u0000` запрещён в строках и ключах на любой глубине (PostgreSQL JSONB его отвергает; проверяется символ в распарсенных строках, литерал «обратный слэш + u0000» допустим) — обе проверки делает `check_structure` итеративным обходом со стеком и ранним выходом до `json.dumps`; `NaN`/`Infinity` (их пропускает парсер тела) и одиночные суррогаты отклоняются как «некорректный JSON»; нарушения — стандартный `422 VALIDATION_ERROR` с `validation[].field` = `path.key` / `body.value` / `query.prefix`. `PUT` — атомарный upsert `INSERT ... ON CONFLICT (user_id, key) DO UPDATE` (параллельные записи одного ключа без ошибок, побеждает последняя); перед ним одним запросом считаются `count(*)` и наличие ключа — лимит 200 ключей проверяется только при создании нового (`409 PREFERENCES_LIMIT_REACHED`), перезапись проходит всегда; гонка двух созданий на границе лимита сознательно не закрывается (лимит мягкий). Фильтр `GET ?prefix=` — через `starts_with()`, а не `LIKE`: `_` входит в алфавит ключа. `DELETE` идемпотентен (`{deleted: 0|1}`, 200). Доступ — только `authenticated`, изоляция по `user_id` из токена (чужие настройки недоступны и `super_admin`); проверки подписки, прав организации и профилей доступа не применяются — запись работает и в read-only режиме организации. В `audit_logs` не пишется. Миграция `c7d8e9f00014`.

> **Центр уведомлений (`notifications`).** Внутриапповая pull-модель: клиент сам запрашивает ленту и счётчик; с `web_push` каждое новое уведомление дополнительно уходит push через FCM (секция «Push через FCM» выше), лента остаётся основным каналом. Одна таблица `notifications`, получатель — `User` (не `OrganizationMember`) — работает и для сотрудника в организации, и для персонального режима; `organization_id` — контекст события (`null` для платформенных/персональных); в ответе `NotificationOut` отдаётся с `checklist_notifications`. `type` — обычный `VARCHAR(48)` без CHECK-ограничения (не SQLAlchemy `Enum` на колонке) — новый тип уведомления будущей фичи не требует миграции схемы; `NotificationType` (`models/notification.py`) — только типобезопасность вызовов `create_notification` внутри бэка, не источник правды для БД. **Публичного эндпоинта создания нет** — уведомления создаёт исключительно сервисный слой (`create_notification`/`bulk_create_notifications`, без `commit` — транзакцией управляет вызывающий код), поэтому создание уведомления атомарно с бизнес-событием (например, назначением теста). `GET /notifications` — лента `created_at DESC`, опц. `unread=true`; `GET /notifications/unread-count` — для бейджа колокольчика; `POST /notifications/{id}/read` — идемпотентно (повторный вызов на уже прочитанном не двигает `read_at`, 200); `POST /notifications/read-all` — массово, только свои непрочитанные. Изоляция по `user_id` на каждом эндпоинте — чужое уведомление недоступно (`404 NOTIFICATION_NOT_FOUND`, существование не раскрывается). Единственный текущий производитель событий — `employee_tests` (`type=test_assigned` при назначении теста). Миграция `6686fd74797c`.

> **Тестирование сотрудников (`employee_tests`).** Паттерн «шаблон → снимок», как у чек-листов: админ/owner создаёт **шаблон** теста (вопросы `single_choice`/`multiple_choice` с вариантами и баллами) и **назначает** его сотрудникам; при старте попытки вопросы/варианты **снимаются в снапшот** (`test_attempt_questions`/`test_attempt_options`) — правка/архивация шаблона после старта попытки не искажает уже сданный результат. Инварианты шаблона (`services/employee_test.validate_template_payload`, единый код `422 TEST_TEMPLATE_INVALID`): ≥1 вопрос, у каждого ≥2 варианта, `single_choice` — ровно один верный, `multiple_choice` — минимум один, `points≥1`, `0≤pass_threshold_percent≤100`, `max_attempts≥1`; та же функция используется в `POST .../test-templates`, `PATCH .../test-templates/{id}` (если передан `questions`) и `POST .../test-templates/validate` (сухая проверка для кнопки «Проверить JSON» в админке, ничего не пишет). **Назначение** (`test_assignments`) — upsert по `UNIQUE(template_id, member_id)`: повторное назначение обновляет только `due_at`, не сбрасывает результаты; для КАЖДОГО нового назначения создаётся уведомление `test_assigned` через `services/notification.bulk_create_notifications` в той же транзакции (`session.flush()` до создания уведомлений — нужен `id` назначения в `payload`). **Прохождение** (`org_member`, сам про себя): старт попытки (`POST .../attempts`) гейтится тремя guard'ами — шаблон не удалён (`400 TEST_TEMPLATE_DELETED`, было `TEST_TEMPLATE_ARCHIVED` до `unified_soft_delete`), не `passed=true` (`409 TEST_ALREADY_PASSED`), `attempts_used < max_attempts` (`409 TEST_ATTEMPTS_EXHAUSTED`); повторный вызов при уже открытой `in_progress` попытке возвращает её же (не плодит дубли), конкурентный старт дополнительно сериализован `SELECT ... FOR UPDATE` на строку назначения. **Грейдинг** (`submit_attempt`/`compute_awarded`) — all-or-nothing: полные баллы вопроса только если множество выбранных вариантов == множеству верных, иначе 0; `percent=round(score/max_score*100)`, `passed` сравнивается со **снимком** `pass_threshold_percent` попытки, не с живым значением шаблона (ADR-003 — колонка `test_attempts.pass_threshold_percent`, отсутствующая в исходной таблице `backend.md`, добавлена по явному текстовому требованию того же документа). После submit денормализуется `test_assignments`: `attempts_used+=1`, `best_percent=max(...)`, `passed` sticky (раз `true` — остаётся), `status` — `passed`/`failed` (если попытки исчерпаны)/`in_progress`. **Реестр для админки** (`GET .../test-templates/{id}/assignments`, `GET .../test-assignments`) отдаёт `TestAssignmentOut` с денормализованными `attempts_used`/`best_percent`/`passed`/`last_attempt_at` + **`last_attempt_id`** (additive nullable — id последней **сданной** попытки; `services/employee_test.get_latest_submitted_attempt_ids`, `DISTINCT ON` тем же паттерном, что `services/overtime.get_latest_overtime_for_shifts`): без этого поля реестр не мог открыть разбор попытки (`GET .../test-attempts/{id}`) — пробел обнаружен на ревью admin-трека (`docs/tasks/employee_tests/STATUS.md`) и закрыт контракт-фиксом аналитика до релиза бэка. Снятие назначения (`DELETE .../test-assignments/{id}`, `test_assignment_unassign`) — безвозвратное: работает при любом `status`/`attempts_used` (ограничение `409 TEST_ASSIGNMENT_HAS_ATTEMPTS` снято решением владельца — история сдач сознательно не сохраняется), попытки и их снимки уходят каскадом (FK `ON DELETE CASCADE`), в той же транзакции удаляется уведомление `test_assigned` этого назначения (иначе тап по нему у сотрудника вёл в `404`); повторный снятие уже удалённого → `404 TEST_ASSIGNMENT_NOT_FOUND`. Soft-delete шаблона также прячет его назначения из обоих реестров: `GET /my/test-assignments`(`/{id}`) фильтрует `TestTemplate.is_deleted IS FALSE` (в т.ч. в `total`; деталь удалённого → `404 TEST_ASSIGNMENT_NOT_FOUND`), `GET .../test-assignments` (админ) — тот же фильтр по умолчанию с обходом через `include_deleted=true`; `GET .../test-templates/{id}/assignments` (шаблон выбран явно) фильтр не применяет. `restore_template` возвращает назначения в оба реестра без отдельной логики. Персональный режим (`organization_id=null`) тестов не касается — только организационные. Миграция `9632b96364fd` (зависит от `notifications` — назначение создаёт уведомление в той же транзакции).

> **Ручной учёт времени и начисления (`manual_time_entry`).** Два независимых инструмента для owner/admin организации, оба явно **исключают** сквозной доступ `super_admin` (`services/common.ensure_admin_or_owner` получил keyword-only `allow_super_admin: bool = True` — оба сервиса зовут его с `allow_super_admin=False`; единственная фича платформы с таким исключением, закреплено тестами на обеих сущностях). **A. Ручные смены** (`services/manual_shift.py`, роутер `api/v1/manual_shifts.py`, ошибки — переиспользуемый `ShiftError`): `POST .../shifts` создаёт смену сразу `finished`/`finish_reason=manual`, чек-листы не создаются; `PATCH .../shifts/{id}` — для `finished` можно менять всё, для `active`/`paused` — только `started_at`/`work_location_id`/`note` (передача `finished_at` завершает смену задним числом: открытая пауза закрывается этим `finished_at`, если начата раньше, иначе удаляется); удалённую смену (`is_deleted=true`) править нельзя (`404 SHIFT_NOT_FOUND`, сначала `restore`). `DELETE .../shifts/{id}` — soft-delete (переиспользует существующую `shifts.is_deleted`, заготовку `fines`); повторный `DELETE` уже удалённой → `404` (невидима). `POST .../shifts/{id}/restore` — **идемпотентно** для уже неудалённой смены (возвращает как есть, не ошибку); для реально удалённой — снимает флаги + проверяет пересечения (`409 SHIFT_OVERLAP`, если за время «удалённости» завели другую смену на этот интервал). **R2 (запрет пересечений)** — `_check_overlap`: `[started_at, finished_at]` не пересекается с интервалом любой другой **неудалённой** смены того же сотрудника **в этой же организации** (персональные и чужие-org смены не участвуют); активная/паузная смена-сосед считается открытой до `now`; касание границами — не пересечение (строгие неравенства `a1 < b2 and b1 < a2`). **R1 (валидация интервала)** — `started_at < finished_at` строго, длительность ≤ 48ч, не в будущем (допуск 60с). **R3 (паузы)** — `_validate_pauses` (работает и над Pydantic `ManualPauseInput`, и над ORM `Pause` — общий контракт `.started_at`/`.finished_at`): границы внутри интервала смены, паузы не пересекаются между собой (касание — можно), суммарно строго короче смены; полная замена списка при `pauses` в PATCH требует, чтобы у смены уже был известен `finished_at` (иначе `422 VALIDATION_ERROR` — нет верхней границы для проверки); если `pauses` не передан, но интервал сместился — существующие паузы ревалидируются против нового окна. Точка/график — `work_location_id` проверяется на принадлежность org (без фильтра архивности — у `WorkLocation` её нет); `work_schedule_id` — снимок планового окна вычисляется **той же** `compute_scheduled_window`, что и `PATCH .../shifts/{id}/schedule` (work_schedules) — логика не дублируется; ручное изменение `started_at` НЕ пересчитывает уже проставленное плановое окно (для этого — повторное применение графика через существующий эндпоинт). **B. Ручные начисления** (`services/adjustment.py`, роутер `api/v1/adjustments.py`, модель `PayrollAdjustment`, ошибки — новый `AdjustmentError`): симметрично `services/penalty.py`, но БЕЗ шаблонов и со знаковой суммой в обе стороны (`amount_minor != 0`, доплата `>0`/удержание `<0`); `occurred_at` — как у штрафов, по умолчанию `= shift.started_at` при переданном `shift_id`, иначе обязателен. `member_id` неизменен после создания (переназначение — только отменой и созданием новой записи). **Прозрачность для сотрудника (R7)** — единый паттерн в обоих сервисах: каждая операция A1–A4/B1–B4 в ТОЙ ЖЕ транзакции пишет `audit_logs` (новые `AuditAction`: `shift.manual_create`/`shift.manual_update`/`shift.delete`/`shift.restore`/`adjustment.create`/`adjustment.update`/`adjustment.delete`, новый `AuditResource.adjustment`) и уведомление сотруднику (новые `NotificationType.shift_manual_changed`/`payroll_adjustment_changed`, `payload` — `{shift_id/adjustment_id, action, ...}`), через `services/notification.create_notification` (без `commit` — коммитит роутер). `ShiftResponse` получил 7 additive-полей: `is_manual`(`created_by_user_id IS NOT NULL`)/`is_edited`(`edited_at IS NOT NULL`)/`manual_note`/`edited_at`/`is_deleted` читаются прямо со смены и видны **везде**, включая персональный `GET /shifts` (сотрудник видит пометку у себя); `edited_by_name`/`created_by_name` (имя админа) — **только орг-контекст**, батч без N+1 (`services/shift.build_manual_actor_names`, объединяет `created_by_user_id`/`edited_by_user_id` страницы в один запрос к `users`). **Payroll — additive**: `adjustment_amount_minor`/`adjustments_count` в `items[]`/`totals` (и `my-earnings`), `net = gross − penalty + adjustment` (обе поправки независимы, штраф по-прежнему не влияет на начисления и наоборот); новый query `include_adjustments` (default `true`, симметрично `include_penalties`); сотрудник только с начислением (без смен/штрафов) всё равно попадает в `items` (union по `user_id`, тот же приём, что у `penalties`); при `granularity != none` начисления НЕ раскладываются по `breakdown` (агрегат уровня сотрудника за период, как и штрафы); в `.xlsx` — колонка «Начисления/удержания, ₽» рядом со «Штраф, ₽». **A5 — новые фильтры списка** `GET /organizations/{id}/shifts`: `include_deleted` (bool, default false — показывать и soft-deleted, для ревизии/восстановления) и `only_manual` (bool, default false — `created_by_user_id IS NOT NULL OR edited_at IS NOT NULL`); оба — И с существующими фильтрами, учитываются в `total`/пагинации, поведение по умолчанию не меняется. **Побочный эффект в моделях:** три новых FK `shifts→users.id` (`created_by_user_id`/`edited_by_user_id`/`deleted_by_user_id`) сделали связь `Shift.user`/`User.shifts` неоднозначной для SQLAlchemy (4 пути FK между таблицами) — потребовался явный `foreign_keys=[user_id]`/`foreign_keys="Shift.user_id"` на обеих сторонах relationship (тот же паттерн, что `Organization.owner`/`owned_organizations` из `admin_created_accounts`). Миграция `c6d7e8f90013` (add columns + create table + 3 FK + 3 индекса + `CHECK amount_minor != 0`), обратима. **Сопутствующие фиксы в существующем коде, вскрытые ревью этой фичи** (soft-delete `shifts.is_deleted` впервые стал реально выставляться — раньше это была заготовка `fines`, ни один эндпоинт её не ставил): `services/overtime.review_overtime_request` не фильтровал `Shift.is_deleted` (в отличие от соседних функций файла) — рассмотрение заявки на переработку по удалённой смене проходило; `DELETE .../shifts/{id}` на `active`/`paused` смене принудительно завершает её (закрывает открытую паузу, `status=finished`) ДО soft-delete — иначе `finished_at` оставался `NULL` навсегда и `restore_shift` считал бы интервал открытым до текущего `now()` при каждой проверке пересечений; `PATCH .../shifts/{id}/schedule` (work_schedules, R7) — третий орг-контекстный вызов `_shift_to_response`, не обновлённый в первой версии диффа, теперь тоже получает `created_by_name`/`edited_by_name`.

> **Разделение начислений (`payroll_breakdown`).** Итог `net_amount_minor` и все прежние суммы не меняются — меняется только раскладка (ТЗ `../docs/tasks/payroll_breakdown/backend.md`, ADR-005/ADR-003). **Категории начислений** (`PayrollAdjustmentCategory`, CRUD в `services/adjustment.py`: `list_categories`/`create_category`/`update_category`/`delete_category`, роутер `api/v1/adjustment_categories.py`, ошибки — `AdjustmentError`): изолированы по организации (чужая → `404 ADJUSTMENT_CATEGORY_NOT_FOUND`), имя trim+1..100 (схема `StringConstraints` + повтор в сервисе → `422 VALIDATION_ERROR`), уникальность живого имени без учёта регистра — быстрая проверка `_ensure_category_name_free` + частичный уникальный индекс как страховка от гонки (`IntegrityError` по имени индекса → `409 ADJUSTMENT_CATEGORY_DUPLICATE`, не 500). Create/rename/delete категории пишут `audit_logs` (`AuditAction.adjustment_category_create/update/delete` = `adjustment_category.*`, `AuditResource.adjustment_category`; колонки аудита — строки, не PG enum, миграция не нужна); переименование в то же имя аудит не пишет. **Начисления:** `category_id` в `AdjustmentCreate`/`AdjustmentUpdate`; назначаемая категория должна быть живой и своей; в PATCH ключ отсутствует — не трогаем, `null` — сброс, повтор текущей (даже удалённой) категории валиден; смена категории попадает в `audit_logs.summary.changed.category_id` и уведомление «изменено». `AdjustmentResponse`/`MyAdjustmentResponse` — `category_id`/`category_name` (имя батчем `get_category_names`, включая удалённые). **Отчёт payroll** (`services/payroll._compute_org_payroll`): `_calc_earnings` на каждой смене считает `base = amount(rate, seconds)` и `overtime = amount(rate, seconds + overtime_seconds) − base` (для `per_shift` — 0), поэтому `base + overtime == gross` точно на уровне смены → дня → корзины → сотрудника → totals и в обоих режимах `granularity`; поля в `items[]`/`totals`/`breakdown[]`. Штрафы и начисления выбираются построчно ОДИН раз (`penalty.fetch_report_penalties`/`adjustment.fetch_report_adjustments` — период по `occurred_at`, фильтр `user_ids` в SQL, имя категории/начало смены/имя автора — одним запросом с outer join), агрегаты строки (`_adjustment_fields`: `adjustment_accrual_minor`, `adjustment_deduction_minor` — по модулю, `adjustments_by_category` — с флагом `category_is_deleted` (false для «Без категории»); сортировка детерминированная: lower(name) → живые раньше удалённых → `created_at` категории → id, «Без категории» последней) и `totals.adjustments_by_category` (`_merge_category_amounts`) считаются из этих строк; при `include_adjustments=false` поля нулевые/пустые. Строки, суженные до сотрудников из итоговых `items` (после `only_missing_rate`), возвращаются в `PayrollComputation` для Excel — `get_org_payroll` отдаёт только `report`. **Excel** (`_build_payroll_xlsx`): «Сводка» — Начислено / в т.ч. за время / в т.ч. переработка / Штраф / Доплаты / Удержания (отрицательным) / колонка на каждую категорию из `totals.adjustments_by_category` (знаковая) / «Без категории» (если есть) / К выплате / …, ИТОГО по всем денежным колонкам; при `include_adjustments=false` колонок доплат/удержаний/категорий нет. «Детализация» — без «Штраф»/«К выплате», с «в т.ч. за время»/«в т.ч. переработка». Новые листы «Начисления и удержания» (при `include_adjustments`) и «Штрафы» (при `include_penalties`): строка на операцию, дата в `tz` отчёта (`ДД.ММ.ГГГГ`), смена — начало в `tz`, сортировка как в «Сводке», затем по дате, строка ИТОГО. Удалённая категория в заголовке «Сводки» и в колонке «Категория» листа начислений — с суффиксом « (удалена)» (иначе удалённая «Премия» и новая живая «премия» неразличимы). **Formula injection:** все строки пользовательского ввода в книге (имена сотрудников/авторов, reason, comment, имена категорий, в т.ч. в заголовках) идут через `_safe_text` — начинающиеся с `=`, `+`, `-`, `@`, `\t`, `\r` получают префикс-апостроф. Свёрнутая колонка «Начисления/удержания, ₽» из `manual_time_entry` заменена «Доплатами»/«Удержаниями». CSV-экспорта нет — не затронут. Response-модели payroll в OpenAPI не публикуются (эндпоинты отдают нетипизированный `ApiResponse`, как и раньше) — схемы `schemas/payroll.py` обновлены для документации/валидации сериализации. Миграция `b1c2d3e4f5a6` (create table + индексы + add column + FK + индекс), только аддитивная, обратима.

> **Тарифы и подписки (`tariffs`, ADR-004 «Доступ = роль × тариф»).** Роль (RBAC, `services/common.py`) и тариф — две ортогональные оси, проверяются раздельно в фиксированном порядке `401 → 403 (роль) → 402 (подписка/read-only) → 402 (лимит/фича)`; тариф никогда не расширяет/не сужает роль и никогда не попадает в JWT — читается из БД при каждом запросе, поэтому смена тарифа применяется мгновенно, без перелогина. **Домен**: `plans` (справочник, `code` PK `standard`/`premium`, сидируется миграцией, не редактируется из админки), `subscriptions` (одна на организацию, хранит ТОЛЬКО ручные состояния `trialing`/`active`/`canceled`), `subscription_events` (append-only журнал, никогда не редактируется/не удаляется). **Эффективный статус** — чистая функция от дат, не колонка (`services/entitlements.py::compute_effective_status`/`_resolve`): `trialing`/`active` пока `now <= reference` (инклюзивно), далее `past_due` пока `now <= reference + GRACE_DAYS(7)` (инклюзивно), затем `suspended`; `canceled` — всегда `canceled`. В `trialing` лимиты/фичи берутся от `premium` независимо от `plan_code` (пробный период = функционал Премиума). **Слой энтайтлментов**: `PlanFeature` (`fines`/`test_import`, 1:1 c `plans.feature_*`, тест `test_plan_feature_matches_plans_columns` в `tests/test_tariffs.py` не даёт разъехаться) + три функции — `require_active_subscription`/`require_feature`/`require_capacity` (`LimitKind.employees`/`locations`). Это НЕ буквальный FastAPI `Depends()` (как формулирует ТЗ), а обычные async-функции сервисного слоя — сознательное отступление, задокументированное в docstring модуля: все ролевые guard'ы кодовой базы (`ensure_owner`/`ensure_admin_or_owner`/`ensure_member`) уже живут в сервисах, а не в `Depends()`; если бы тарифные проверки шли через `Depends()`, FastAPI резолвил бы их до тела хендлера — то есть до ролевой проверки внутри сервиса — и порядок `403→402` сломался бы (утечка факта неактивной подписки пользователю без роли). Поэтому все вызовы `require_*` стоят СРАЗУ ПОСЛЕ существующей ролевой проверки в каждой из ~20 затронутых сервисных функций (`organization.py`, `member_account.py`, `work_location.py`, `checklist_template.py`+`checklist_assignment.py`+`checklist_location.py`+`checklist_override.py` (общий хелпер `_check_admin_or_owner`), `organization_role.py`, `organization_settings.py`, `work_schedule.py`, `knowledge.py`, `manual_shift.py`, `payroll.py`, `overtime.py` (только `review_overtime_request` — админское согласование; собственные заявки сотрудника read-only не блокирует), `employee_test.py`, `penalty.py`, `shift.py::_resolve_org_shift_start`). **Не тронуты умышленно** (employee-самообслуживание, не «рост»/управление, `docs/BILLING.md` §5: сотрудникам про тарифы не сообщается вообще): `my_tests.py` (старт/сдача попытки), `overtime.create_overtime_request`/`delete_own_overtime_request`, чек-листы активной смены (`checklist_instances.py` — структурно ограничены статусом смены, read-only-проверка там избыточна), `files.py` (не org-scoped по пути). **Лимиты (мягкий энфорсмент, три точки роста)**: `POST .../members` (+`require_capacity(employees)`, actor уже известен — переиспользован для super-admin-байпаса read-only), `POST /organizations/join/{invite_code}` (+`require_capacity(employees)` у организации, к которой присоединяются), `POST .../locations` (+`require_capacity(locations)`). **Grandfathering**: `require_capacity` сравнивает `usage >= limit` в момент ДОБАВЛЕНИЯ — уже существующие сверх лимита сущности не трогаются никаким кодом (нет фоновой задачи-чистильщика), просто дальнейший рост блокируется. **Read-only** (`suspended`/`canceled`): `require_active_subscription(session, org, actor_id)` — сама проверяет `is_super_admin(actor_id)` и молча пропускает (единственный явный обход read-only), иначе 402 `SUBSCRIPTION_INACTIVE`; вызывается без знания о ролевой модели конкретного эндпоинта — только `(session, org, actor_id)`. Организация без строки `subscriptions` вовсе (в проде невозможно — гарантируют автосоздание + data-миграция; в тестах бывает — 17 существующих файлов создают `Organization` напрямую через ORM, минуя сервис) — все три `require_*` **fail-open** (`_get_subscription_or_none`, не бросают `SUBSCRIPTION_NOT_FOUND`): отсутствие подписки не должно превращать организацию в кирпич из-за бага провижининга, и не должно ломать существующий тестовый парк. Явные исключения из read-only (проверяются НЕ вызовом `require_active_subscription` — а просто отсутствием вызова на этих путях): `POST /shifts/{id}/finish`/`pause`/`resume`, мутации чек-листов активной смены, `DELETE .../members/{user_id}` (выход/исключение), `DELETE /organizations/{id}` (владелец). `POST /shifts/start` блокируется точечно внутри `_resolve_org_shift_start` — **после** проверки членства (403 раньше 402), персональные смены (`organization_id=null`) не задеты никогда. **Фичи**: `require_feature(fines)` на create/update/restore штрафов и шаблонов штрафов (НЕ на `DELETE`/`GET`/`my-penalties` — уже выписанный штраф участвует в зарплате, снять или посмотреть можно всегда, запрещено только плодить новые); `require_feature(test_import)` только на `POST .../test-templates/validate` (не мутирует БД — read-only-проверка ей не нужна, `POST .../test-templates` создание ВРУЧНУЮ остаётся в Стандарте). **Автосоздание**: `entitlements.create_subscription_for_org` вызывается из `organization.create_organization` в той же транзакции — `premium`/`trialing`/14 дней + событие `created` (`actor_user_id` = создавший super_admin). **Admin-эндпоинты** (`services/subscription.py`, `api/v1/admin_subscriptions.py`): реестр (`list_admin_subscriptions` — фильтрация/сортировка по эффективному статусу считается в Python после одного batch-запроса с usage-подзапросами, не SQL-CASE — статус не хранится колонкой; опциональный `expiring_soon` фильтрует ДО пагинации по `entitlements.is_expiring_soon` — статус `trialing`/`active` и `0<=days_left<=7`, ровно тот же предикат, что даёт `expiring_in_7_days` в `get_summary`, — техдолг backend.md «Контракт доработок», закрыт вынесением предиката в общую функцию; элемент списка несёт эффективные `limits` — тем же правилом, что `build_subscription_payload` (`premium` в `trialing` независимо от `plan_code`)), `patch_subscription` (ручная правка, событие `plan_changed`/`status_changed`), `extend_subscription` (`_add_months` — календарный сдвиг с клампом дня конца месяца, `base = max(now, current_period_end ?? trial_ends_at)`, сброс `last_expiry_notice_days`, событие `extended`/`plan_changed`), `get_summary` (MRR = сумма цен организаций с эффективным `active`, `by_plan` — по СТОРОННЕМУ `plan_code`, не эффективному; `expiring_in_7_days` и фильтр `expiring_soon` реестра переиспользуют одну функцию `entitlements.is_expiring_soon`, поэтому разойтись не могут — покрыто тестом `test_expiring_soon_count_matches_summary_expiring_in_7_days`). `build_subscription_payload` — общая полезная нагрузка для `GET .../subscription` И additive-поля `GET /organizations/{id}.subscription`: `plan_code`/`plan_name`/`price_minor`/`currency` — сохранённый план, `limits`/`features` — эффективный (расхождение при `trialing` — намеренно, так в ТЗ). **Celery** `tasks/subscriptions.py::notify_subscription_status` (`notify-subscription-status`, ежедневно 08:00 UTC): за 7/3/1 день до истечения — `subscription_expiring` (получатели owner+admin-участники, антидубль `last_expiry_notice_days`: шлётся только если `NULL OR > threshold`); при переходе в `suspended` — `subscription_suspended` один раз (идемпотентность через сентинел `0` в ТОМ ЖЕ поле — в ТЗ нет отдельной колонки под это; `0` никогда не выдаётся как реальный порог 7/3/1); self-healing — если статус вернулся в `trialing`/`active` с запасом > 7 дней (продление минуя `extend`, напр. через `PATCH`), устаревший антидубль сбрасывается в `NULL`. Тестовая инфраструктура: `plans` сидируется один раз на сессию (`_seed_plans`, как в проде — миграцией, не рантаймом) и не участвует в очистке между тестами ни в одном из двух режимов (см. «Тестовое окружение» выше). Ошибки — `SubscriptionError` (`SUBSCRIPTION_INACTIVE`/`PLAN_LIMIT_REACHED`/`PLAN_FEATURE_UNAVAILABLE` 402, `SUBSCRIPTION_NOT_FOUND`/`PLAN_NOT_FOUND` 404). Миграции `fe0f10f98052`(plans+seed)/`7ed3d5a9649d`(subscriptions)/`83e8937dc81f`(subscription_events)/`cd0999882d68`(data: существующим org без подписки — `premium`/`active`/30 дней, идемпотентно по отсутствию строки, событие `created` c `actor_user_id=null`; UUID генерируются в Python, не `gen_random_uuid()`). Подробности — `docs/tasks/tariffs/backend.md`, `docs/decisions/004-access-role-times-plan.md`, `docs/BILLING.md`.

> **Тариф «Старт» и апгрейд на любой более дорогой тариф (`tariff_start`, 2026-12-09).** Три тарифа: Старт (2 500 ₽/мес, 5 сотрудников, 1 точка, без штрафов и импорта тестов), Стандарт (5 000 ₽, 15/3, **штрафы — да**, импорт — нет), Премиум (10 000 ₽, без лимитов, всё). Данные — миграция `b5d1e7a3c902` (только данные, схема та же); её downgrade возвращает `standard.feature_fines=false` и удаляет `start`, но падает с понятной ошибкой, если на `start` ссылаются подписки или платежи (строка плана блокируется `FOR UPDATE` до подсчёта ссылок — FK берёт `FOR KEY SHARE`, новая ссылка не проскочит). **Порядок тарифов — данными** (`price_minor`, при равенстве `sort_order`; `entitlements.list_active_plans_by_price`), `PREMIUM_PLAN_CODE` остаётся только тарифом триала и новой организации. **Апгрейд** (`services/billing.py`): с фактического тарифа подписки на любой активный тариф строго дороже; доплата `(price(целевой) − price(текущий)) × months_remaining`. `GET .../billing/options` → `upgrades[]` (по возрастанию цены; недоступные — `available=false` + `reason` `not_applicable`/`no_paid_period`/`amount_limit` (доплата выше `billing_max_payment_minor`; админка скрывает недоступные карточки, checkout такого апгрейда — прежний 422 `PAYMENT_AMOUNT_LIMIT`), без суммы, но с целевым тарифом) и **deprecated** `upgrade` = последний элемент `upgrades` (в том числе с `amount_limit`) либо `{available:false, reason:"already_premium"}` на самом дорогом тарифе (в схеме ответа — `Field(deprecated=...)`, но ручка отдаёт `ApiResponse` без `response_model`, поэтому в OpenAPI пометки нет: устаревание описано в `description` эндпоинта; удалить отдельной задачей после выкатки админки). `POST .../billing/checkout kind=upgrade`: `plan_code` не из `upgrades` (тот же, дешевле, неактивный, несуществующий) → 422 `VALIDATION_ERROR` «Апгрейд возможен только на более дорогой тариф» — **раньше Премиум → Премиум давал 409 `UPGRADE_NOT_APPLICABLE` (`already_premium`), теперь 422**; недоступный по статусу → 409 как раньше. **Применение апгрейда** ставит `plan_code` из платежа, `current_period_end` не сдвигается, заметка события — «апгрейд до тарифа <name>». Целей апгрейда теперь несколько, поэтому checkout пишет в metadata ЮKassa `from_plan_code` — тариф, от цены которого посчитана доплата, — а `apply_payment` (`_upgrade_skip_reason`) применяет апгрейд, только если подписка всё ещё на этом тарифе, целевой тариф дороже текущего и остаток периода не больше оплаченных месяцев (`compute_upgrade_months_remaining(current_period_end, now) <= payment.months`). Иначе (оплачены два апгрейда со Старта; повторный счёт на тот же апгрейд; тариф сменил super_admin; после выставления счёта оплачено продление и остаток вырос) платёж — `succeeded` без применения (`applied_at` NULL — строка подсвечена в реестре платежей super_admin, лог `billing_upgrade_not_applied` с `reason` `source_plan_changed`/`target_not_more_expensive`/`period_changed`, разбор и возврат — вручную), как при удалённой организации: молча взять переплату, понизить тариф или дать дорогой тариф на неоплаченные месяцы нельзя. Платежи до выкатки без `from_plan_code` — проверки цены и остатка периода (повторный апгрейд на тот же тариф теперь тоже не применяется молча). Переиспользование pending-платежа (`_find_reusable_pending_payment`) сверяет и `amount_minor`: апгрейд на Премиум со Старта и со Стандарта — разные счета. **Правило оплаченного периода** (ревью координатора 2026-12-09): пока эффективный статус подписки `active` (`entitlements.compute_effective_status`, а не сырой `current_period_end`), продлевать можно только текущий тариф — применённое продление сразу ставит тариф платежа на весь период, и оплаченный период сменил бы цену (Старт на 6 мес + продление Премиума на 1 мес = Премиум на ~7 мес, потеря ~45 000 ₽; в обратную сторону — оплаченный дорогой период стал бы дешёвым). На дороже — только апгрейд с доплатой, на дешевле — после окончания периода. `billing/options.extend` при `active` содержит только текущий тариф (админка строит карточки из `extend`); `checkout kind=extend` на другой тариф → 422 `VALIDATION_ERROR`: дороже — «Перейти на более дорогой тариф можно доплатой — кнопка „Перейти на <тариф>“», а если апгрейд на этот тариф недоступен (`amount_limit`) — «Перейти на более дорогой тариф можно после окончания оплаченного периода (до ДД.ММ.ГГГГ)»; дешевле — «Перейти на более дешёвый тариф можно после окончания оплаченного периода (до ДД.ММ.ГГГГ)», дата — `current_period_end` в таймзоне организации (`organizations.timezone`, битая — UTC). Известное ограничение: если текущий тариф подписки снят с продажи (`plans.is_active=false`), в оплаченный период продлить нечего — продление своего тарифа отдаёт 404 `PLAN_NOT_FOUND` (`get_active_plan`), другие тарифы закрыты правилом; остаётся апгрейд с доплатой на более дорогой или продление после окончания периода. Сейчас архивных тарифов нет; при архивации тарифа с живыми подписками правило нужно пересмотреть. Защита от устаревших ссылок при применении: продление другого тарифа, оплаченное при `active` (счёт выставлен в триале или до апгрейда), — `succeeded` без применения, лог `billing_extend_not_applied`, `reason=plan_changed_during_paid_period`. Пропуск окончательный: `apply_payment` применяет только платёж в статусе `pending`, поэтому повторная доставка вебхука после конца периода или после ручного возврата не применит отклонённый платёж (лог `billing_apply_already_processed`). Триал, past_due/grace, suspended и canceled — без ограничений; ручная смена тарифа super_admin (`PATCH`/`extend` в `admin_subscriptions`) не ограничена. Хелпер — `services/billing._extend_plan_locked`. **Откат:** после первой подписки или платежа на `start` откат образа без миграции небезопасен — старый код не знает `start` в порядке тарифов и считает апгрейд со Старта как со Стандарта (доплата занижена); downgrade миграции `b5d1e7a3c902` в этом случае и так откажет. Только исправление вперёд. **Тексты 402** (`entitlements.py`): `PLAN_FEATURE_UNAVAILABLE` — «<Фича> доступны на тарифах Стандарт и Премиум» (активные тарифы с фичей по возрастанию цены, согласование «доступен/доступны», без таких тарифов — «… недоступны на текущем тарифе»); `PLAN_LIMIT_REACHED` — «В тарифе Старт лимит — 1 рабочая точка. Больше — на тарифе Стандарт» (подсказка — самый дешёвый активный тариф, где лимит больше текущего использования или без лимита; с учётом grandfathering это может быть не следующий по цене). Коды и статусы ошибок не менялись. Подробности — `../docs/tasks/tariff_start/backend.md`.

---

## Сервисы

| Файл | Описание |
|------|----------|
| `services/auth.py` | Регистрация, верификация, логин, refresh, logout; access/refresh — HS256 через `PyJWT` (`core/security.py`, с pyjwt_migration 2026-12-09; токены, выпущенные прежним python-jose, принимаются — формат тот же, `tests/test_jwt_tokens.py`), ошибки разбора — `jwt.InvalidTokenError` → `401 INVALID_TOKEN`; **admin_created_accounts:** `_find_user_by_ident` — поиск по `lower(login)`, затем `lower(email)` (>1 совпадения по email → отказ + warning), `login()` принимает нормализованный идентификатор вместо email |
| `services/member_account.py` | **admin_created_accounts:** учётки, заводимые админом организации (`create_member`/`reset_password`/`update_member_login`); сброс пароля и смена логина — только для `users.created_by_org_id == org_id`, иначе `PASSWORD_RESET_NOT_ALLOWED`; пароль по умолчанию — `core/security.generate_password` (10 симв., без визуально неоднозначных, гарантированно буква+цифра); сброс пароля отзывает все refresh-токены и сбрасывает `lockout` по login/email |
| `services/oauth_tokens.py` | Верификация id-токенов Google/Apple: JWKS-fetch с TTL-кэшем (форс-рефетч при неизвестном kid), RS256-decode (`PyJWT`: подпись, `iss`/`aud`/`exp`/`iat`, обязательные claims, допуск 10 с; любая `jwt.PyJWTError` → `400 INVALID_OAUTH_TOKEN`), нормализация `email_verified` (bool/строка → `True`/`False`/`None`), отказ при явном `False` → `OAuthClaims` |
| `services/oauth_provider_settings.py` | CRUD/чтение `oauth_provider_settings` (5 валидных комбинаций provider×client_type), `require_provider_setting` (kill-switch/не настроено → `OAUTH_PROVIDER_NOT_CONFIGURED`) |
| `services/oauth.py` | Бизнес-логика входа: поиск по `sub`/автолинк по email (только при `email_verified is True`, иначе `OAUTH_EMAIL_NOT_VERIFIED`; к неподтверждённому аккаунту — с обнулением пароля, удалением кодов подтверждения и отзывом refresh-токенов, `oauth_unverified_link`)/регистрация, выдача токенов, `get_oauth_config` для публичного эндпоинта |
| `services/shift.py` | Lifecycle смен, статистика, автозавершение; **checklist_reports:** `validate_checklists_filter`, фильтр `checklists` в `get_org_shifts` (`_checklists_summary_subquery`/`_checklists_filter_condition`, join до пагинации); **member_display_name:** `ShiftIdentity.display_name`, `build_org_shift_identities`/`get_org_stats` обогащают `display_name` без N+1; **work_schedules:** `_resolve_org_shift_schedule` (R3 — резолв графика при старте), `compute_late_seconds` (R5), `_auto_finish_stale_for_user` переписан на `scheduled_end_at` (R4, только org-смены) + пишет аудит, `_has_overtime_condition`/`validate_has_overtime_filter` (фильтры списка org-смен); **manual_time_entry:** `get_org_shifts` получил `include_deleted`/`only_manual` (A5), `build_manual_actor_names` (имя админа created_by/edited_by без N+1 для орг-эндпоинтов); **shift_geo_photo_fallback:** `_resolve_geo_fallback_input` (контекстные проверки пары `geo_fallback_*` до похода в БД), ветка фолбэка в `_resolve_org_shift_start` (гео вкл + фото ⇒ точка обязательна), `_claim_geo_fallback_photo` (валидация файла + `is_attached=true` под `SELECT ... FOR UPDATE` — защита от повторного использования снимка), фильтр `geo_fallback` в `get_org_shifts`; **shift_personal_guard:** `_is_member_of_active_org` (есть ли строка `organization_members` в неудалённой организации) — guard персонального старта в `start_shift` до `_auto_finish_stale_for_user` → `409 PERSONAL_SHIFT_NOT_CONFIRMED` без `personal_confirmed=true` |
| `services/work_schedule.py` | Графики работы (`WorkScheduleError`): CRUD, назначения (роли/точки/личные overrides — калька `checklist_assignment.py`+`checklist_location.py`), `_compute_effective_schedules`/`get_effective_schedules` (R1 — глобальный/по точке/по роли канал + add/remove, отличие от чек-листов: график без привязок действует на всех), `compute_scheduled_window` (R2 — плановое окно с корректной обработкой ночных графиков и DST), `get_my_schedules`/`_build_my_schedule_items` (эффективный набор + плановое окно "сейчас" для мобилки), `change_shift_schedule` (R7) |
| `services/overtime.py` | Заявки на переработку (`OvertimeError`): `create_overtime_request`/`delete_own_overtime_request` (владелец смены), `review_overtime_request` (owner/admin), `list_org_overtime_requests` (реестр), `get_latest_overtime_for_shifts` (для `ShiftResponse.overtime`, DISTINCT ON), `get_approved_overtime_minutes_by_shift` (для payroll) |
| `services/organization.py` | CRUD организаций, инвайты, участники; **member_display_name:** `normalize_display_name` (trim/collapse `\n\r\t`→space, пусто→`None`, 1–100 символов иначе `INVALID_DISPLAY_NAME`, управляющие символы отклоняются), `update_member_display_name` (owner/admin/super_admin через `ensure_admin_or_owner`); **work_schedules:** `validate_timezone` (`zoneinfo`, иначе `INVALID_TIMEZONE`), `update_organization` принимает `name`/`timezone` независимо опционально; **admin_created_accounts:** `get_member` — единичный участник с загруженными user/custom_role, без проверки прав (переиспользуется `member_account.py`) |
| `services/work_location.py` | CRUD рабочих точек |
| `services/organization_settings.py` | CRUD настроек организации; **work_schedules:** `_count_active_schedules`, валидация `require_schedule=true` без графиков → `SCHEDULE_REQUIRED_NO_SCHEDULES`, `get_late_tolerance_minutes_map` (батч для персональной истории смен) |
| `services/organization_role.py` | Кастомные роли организации и их назначение members (`RoleError`) |
| `services/checklist_template.py` | Шаблоны чек-листов, пункты (+`photo_requirement`/`photo_source`), reorder, архивация (`ChecklistError`); **checklist_notifications:** `NotificationRuleSpec`, `_replace_notification_rules` (полная замена с обновлением на месте по `id`), `get_notification_rules_for_templates` (batch для ответов и планирования) |
| `services/checklist_notification.py` | **checklist_notifications:** `compute_due_at`/`schedule_jobs_for_instances` (R1, async), sync-ядро `dispatch_due_jobs` (R2), `notify_shift_checklists_incomplete` (R3), `manager_user_ids` (R4), тексты `reminder_text`/`overdue_text`/`incomplete_text`; async-путь вызывает sync-ядро через `run_sync` |
| `services/checklist_assignment.py` | Назначение шаблонов ролям, личные overrides (bulk PUT), вычисление эффективных шаблонов (`_compute_effective` — role/location/schedule-ограничения как AND, personal_add − personal_remove; фильтр по графику применяется при старте смены) |
| `services/checklist_location.py` | Привязка шаблонов к точкам (`checklist_template_locations`): симметричные `set_template_locations`/`set_location_templates`, `get_location_only_template_ids` (новый канал назначения), `matches_location`/`get_location_ids_for_templates` (переиспользуются assignment/instance) |
| `services/checklist_schedule.py` | Полная замена привязок шаблона к активным графикам (`set_template_schedules`), batch-чтение `schedule_ids` и проверка принадлежности организации |
| `services/checklist_override.py` | Гранулярный upsert/delete/list личных overrides (ON CONFLICT DO UPDATE) |
| `services/checklist_instance.py` | Создание снимков в смене, заполнение пунктов, привязка/отвязка фото, единый пересчёт «satisfied» (`_recompute_instance_status`), finalize, `cleanup_shift_photo_files`; **checklist_reports:** `get_checklists_summary_for_shifts` (сводка для `ShiftResponse`, без N+1), `list_org_checklist_instances` (реестр организации с фильтрами/сортировкой/пагинацией); **member_display_name:** `OrgChecklistInstanceRow.display_name` через outerjoin `OrganizationMember` в том же запросе |
| `services/common.py` | Общие guard-функции org-доступа (`ensure_owner/ensure_member/ensure_admin_or_owner`) со сквозной веткой super_admin (`AccessError`); **manual_time_entry:** `ensure_admin_or_owner` получил keyword-only `allow_super_admin: bool = True` — `allow_super_admin=False` отключает ветку super_admin (единственное намеренное исключение из платформенного инварианта, все существующие вызовы не меняют поведение) |
| `services/manual_shift.py` | **manual_time_entry:** ручные смены (`create_manual_shift`/`update_manual_shift`/`delete_shift`/`restore_shift`), переиспользует `ShiftError`; валидации интервала/пересечений/пауз (`_validate_interval`/`_check_overlap`/`_validate_pauses`), снимок графика той же логикой, что `work_schedule.compute_scheduled_window`; каждая операция пишет `audit_logs` + уведомление `shift_manual_changed` в одной транзакции |
| `services/adjustment.py` | **manual_time_entry:** ручные начисления/удержания (`AdjustmentError`): CRUD (`create_adjustment`/`list_adjustments`/`update_adjustment`/`delete_adjustment` — soft-delete), `list_my_adjustments`, данные для payroll (`fetch_report_adjustments` — строки отчёта, `aggregate_member_adjustments`); каждая операция пишет `audit_logs` + уведомление `payroll_adjustment_changed` в одной транзакции; **payroll_breakdown:** категории (`list_categories`/`create_category`/`update_category`/`delete_category`, `count_adjustments_by_category`, `get_category_names`, `parse_category_filter`), `category_id` в create/update/list |
| `services/payroll.py` | История ставок участников (CRUD, `PayrollError`), действующие ставки batch-запросом (DISTINCT ON), расчёт payroll/my-earnings «на лету» (+штрафы: `include_penalties`, `net`), суточная разбивка (`_build_breakdown`) + экспорт `.xlsx` (`export_org_payroll`/`_build_payroll_xlsx`); **member_display_name:** `display_name` в `items[]` обеих проекций (агрегат/`granularity` с разбивкой), тем же batch-запросом `OrganizationMember`, что и ставки; **work_schedules (R8):** `_calc_earnings` расширен `overtime_seconds`/`planned_seconds`/`planned_amount_minor`/`delta_amount_minor`/`late_count`/`late_seconds_total` — `paid_seconds = worked + approved-переработка` (по нему `gross` для `hourly`; `per_shift` игнорирует), план — окно графика или факт (без графика); **manual_time_entry:** `include_adjustments` (default true), `adjustment_amount_minor`/`adjustments_count` в `items[]`/`totals`/`my-earnings`, `net = gross − penalty + adjustment`, колонка «Начисления/удержания, ₽» в XLSX (с payroll_breakdown — «Доплаты»/«Удержания» + категории); **payroll_breakdown:** `base_amount_minor`/`overtime_amount_minor`, `adjustment_accrual_minor`/`adjustment_deduction_minor`/`adjustments_by_category`, `_compute_org_payroll` → `PayrollComputation` (отчёт + строки операций — один источник для агрегата и листов «Начисления и удержания»/«Штрафы»); **shift_history_earnings (ADR-005):** округление half-up вынесено в `_shift_amount_minor` — атомарно на каждой смене (заменяет прежнее round-once на итог/день, ADR-002 помечен superseded); `get_shift_earnings_map(session, shifts)` — блок `earnings` для `GET /shifts`/`GET /shifts/{id}` батчами без N+1 (member_id по (org_id,user_id), история ставок, `overtime.get_approved_overtime_minutes_by_shift`, `penalty.aggregate_penalties_by_shift`, `adjustment.aggregate_adjustments_by_shift` — 5 запросов на страницу вне зависимости от числа смен); штрафы/корректировки в `earnings` — только привязанные к САМОЙ смене (`shift_id`), не все за период сотрудника |
| `services/penalty.py` | Штрафы и шаблоны (`PenaltyError`): CRUD шаблонов, назначение со снимком из шаблона/кастом, список/деталь/правка/снятие (soft-delete), `my-penalties`, агрегаты для payroll (`aggregate_penalties_by_user`/`aggregate_member_penalties`); **penalty_notifications:** create/фактическая правка/снятие/восстановление штрафа пишут сотруднику уведомление `penalty_changed` в той же транзакции; **member_display_name:** `display_name` в `PenaltyResponse` (`_build_penalty_payloads`, `api/v1/penalties.py`) тем же batch-запросом, что и `user_id`; **shift_penalties_column:** `get_penalties_summary_for_shifts` — сводка живых штрафов по сменам страницы одним `GROUP BY shift_id, currency` (мультивалютность вне scope: валюта самого раннего штрафа, `count` и сумма — только по ней) |
| `services/knowledge.py` | База знаний (`KnowledgeError`): дерево узлов (M1–M6), ACL-резолюция employee с приоритетом категорий (`_resolve_employee`, индекс ACL без N+1), фильтрация дерева, привязка/отвязка файлов страницы через `content` (diff + `delete_file`), чистка файлов поддерева до каскада, замена ACL (A1/A2) |
| `services/admin.py` | Платформенные операции super_admin: список/детали пользователей, смена роли, обзор организаций, статистика (`AdminError`) |
| `services/audit.py` | Запись аудита (`record` async / `record_sync` для Celery, в той же транзакции) и чтение ленты организации с именами инициаторов |
| `services/lockout.py` | Блокировка аккаунта по неудачным логинам (Redis-счётчик с TTL); **admin_created_accounts:** ключ — по нормализованному идентификатору входа (login или email), не только email |
| `services/email.py` | Вызывающая граница доставки кодов подтверждения (`deliver_verification_code`): флаг `email_enabled`, реестр провайдеров `_PROVIDERS` по `settings.email_provider`, ошибка → `AuthError("EMAIL_SEND_FAILED")` (`smtp_email`) |
| `services/email_provider.py` | Протокол `EmailProvider` (`send_verification_code`) + `EmailDeliveryError` — граница, которую реализует каждый провайдер |
| `services/email_sendpulse.py` | Единственный сегодня провайдер: SendPulse REST API (`httpx`) — статический API-ключ напрямую в `Authorization: Bearer`, `POST /smtp/emails` с HTML-телом в base64 |
| `services/email_template.py` | Рендер письма «Код подтверждения» из `templates/verification_code_email.html` (собран из `docs/email-templates/verification-code/index.mjml`) — подстановка кода/TTL строковой заменой |
| `services/file_storage.py` | Файловое хранилище: политики категорий (`CATEGORY_POLICIES`), валидация размера/реального MIME, генерация ключа, реестр `files`, presigned URL, удаление, права по category (`FileError`); **shift_geo_photo_fallback:** категория `shift_geo_photo` (политика как у `checklist_photo`: загрузка — любой участник org, чтение — владелец/admin/owner org/super_admin) |
| `services/user_preference.py` | Личные настройки (`PreferenceError`, `PREFERENCES_LIMIT`=200): `list_preferences` (опц. `prefix` через `starts_with`), `put_preference` (проверка лимита + upsert `ON CONFLICT DO UPDATE`), `delete_preference` (идемпотентно, 0/1) |
| `services/notification.py` | Центр уведомлений (`NotificationError`): `create_notification` (`Notification | None` — подавляет отфильтрованные настройками)/`bulk_create_notifications` (1 batch-запрос к `user_notification_preferences`, без `commit`), `list_notifications`/`count_unread`/`mark_all_read` (опц. `organization_id`), `get_notification` (своё, иначе 404), `mark_read` (идемпотентно) |
| `services/notification_preference.py` | **notification_preferences:** настройки уведомлений пользователя по организациям и 7 группам `NotificationGroup`: `list_user_notification_preferences` (1 запрос), `update_user_notification_preference` (атомарный upsert `ON CONFLICT DO UPDATE` со слиянием `disabled_groups` в SQL), `is_notification_allowed`/`is_notification_allowed_async`/`load_preferences_batch_async` (async-фильтрация), `filter_allowed_user_ids_sync` (sync batch-фильтрация для Celery Beat и чек-листов) |
| `services/push.py` | **web_push**, sync (Celery): `claim_pending` (захват `pending` под `FOR UPDATE SKIP LOCKED`, переход `sent`/`skipped` двумя UPDATE на пачку), `build_data`/`push_tag`/`fit_data`/`build_message`, `chunk_deliveries`/`send_deliveries` (`ensure_access_token` и `send_each` пачками из целых уведомлений; сбой всей пачки — OAuth, исключение, соединение с FCM не установлено — останавливает отправку), `drop_moved_devices` (перепроверка владельца перед отправкой), `release_claims` (уведомления без единого ответа FCM, моложе 30 мин — обратно в `pending` с отметкой времени, пауза 1–5 мин), `has_release_backlog` (идёт ли серия сбоев), `classify` (ответ FCM → исход; `network` — только если причина `NewConnectionError`/`ConnectTimeoutError`/`NameResolutionError`), `apply_results` (устройства: удаление по ответу о токене, `failure_count`/`last_error_at`, `last_success_at`; цели повтора), `delete_stale_devices` (60 дней без регистрации), `retry_countdown`/`load_retry` |
| `services/push_device.py` | **web_push**, async (`PushError`): `register_device` (upsert по `md5(token)`, перенос, лимит 10, advisory-lock), `delete_device` (своё, иначе 404), `delete_device_by_token` (для logout) |
| `services/employee_test.py` | Тестирование сотрудников (`TestError`): CRUD шаблонов + инварианты (`validate_template_payload` — единый `TEST_TEMPLATE_INVALID`), `validate_template_only` (сухая проверка); назначения (`assign_template` — upsert + уведомление `test_assigned` в той же транзакции, `list_template_assignments`/`list_org_assignments`/`delete_assignment`, `get_latest_submitted_attempt_ids` — `DISTINCT ON`, для `TestAssignmentOut.last_attempt_id`); прохождение (`start_attempt`/`submit_attempt`/`compute_awarded` — all-or-nothing грейдинг); `get_attempt_review` (админский разбор попытки) |
| `services/entitlements.py` | **tariffs:** слой энтайтлментов (`SubscriptionError`, `EffectiveStatus`, `PlanFeature`, `LimitKind`, `GRACE_DAYS`, `EXPIRING_SOON_DAYS`(7)): `compute_effective_status`/`grace_ends_at`/`days_left`/`period_reference` (чистые функции от дат через общий `_resolve`), `is_expiring_soon` (единый источник правды для «истекает в ближайшие N дней» — переиспользован в `list_admin_subscriptions` (`expiring_soon`) и `get_summary` (`expiring_in_7_days`), чтобы фильтр реестра и счётчик сводки не расходились), `get_plan`/`get_active_plan`/`list_active_plans` (по `sort_order`, витрина)/`list_active_plans_by_price` (по `price_minor`, затем `sort_order` — порядок апгрейда и текстов 402, tariff_start)/`get_subscription`/`get_effective_plan`, `count_employees`/`count_locations`, три проверки `require_active_subscription`/`require_feature`/`require_capacity` (вызываются из сервисов сразу после ролевых guard'ов — НЕ FastAPI `Depends()`, см. docstring модуля), `create_subscription_for_org` (автосоздание при `POST /organizations`) |
| `services/subscription.py` | **tariffs:** `list_plans` (витрина), `build_subscription_payload` (общая нагрузка для `GET .../subscription` и additive-поля `GET /organizations/{id}`), admin-операции — `list_admin_subscriptions` (реестр, фильтр/сортировка в Python, опциональный `expiring_soon` через `entitlements.is_expiring_soon`, строка несёт `effective_plan` → `limits`), `patch_subscription`/`extend_subscription` (`entitlements.add_months` — календарный сдвиг с клампом дня, переиспользуется `services/billing.py`), `list_events`, `get_summary` (MRR/по статусу/по тарифу, `expiring_in_7_days` через тот же `entitlements.is_expiring_soon`) |
| `services/billing_calc.py` | **online_payments:** чистые расчётные функции без БД/сети — `compute_extend_amount` (скидка 0/5/10% за период, округление вниз до рубля), `compute_upgrade_months_remaining` (`ceil` от 30-дневного «месяца», минимум 1), `compute_upgrade_amount(from_price_minor, to_price_minor, months)` (линейная разница цен × месяцы; «откуда» — фактический тариф подписки, tariff_start) |
| `services/yookassa_client.py` | **online_payments:** интеграция с ЮKassa API v3 (`httpx`, HTTP Basic `shopId`/`secretKey`): `create_payment`/`get_payment`, конвертация копейки↔десятичный рубль (`Decimal`), `is_trusted_webhook_ip` (официальный список сетей ЮKassa для вебхука), `YooKassaClientError`; низкоуровневые `_create_payment_request`/`_get_payment_request` изолированы для мокания в тестах (как `email_sendpulse._send_email_request`) |
| `services/billing.py` | **online_payments:** `PaymentError`; витрина (`get_billing_options`, `_build_upgrade_options` — список апгрейдов на каждый активный тариф дороже текущего, переиспользуется и в `create_checkout`, единая точка правды доступности и суммы апгрейда; `_legacy_upgrade_option` — deprecated одиночный `upgrade`), `create_checkout` (пересчёт суммы на сервере, переиспользование pending младше 15 мин), применение платежа — `apply_payment` (`SELECT ... FOR UPDATE` по подписке, идемпотентность по `applied_at`, перечитывание платежа ПОСЛЕ захвата лока; устаревшие оплаты — `succeeded` без применения через `_mark_paid_not_applied`: апгрейд — `_upgrade_skip_reason`, продление другого тарифа в оплаченный период — `_extend_plan_locked`), `reconcile_payment`/`mark_payment_canceled`/`apply_refund`, `process_webhook_event` (диспетчер `payment.succeeded`/`payment.canceled`/`refund.succeeded`), `get_payment_for_org` (поллинг статуса — reconcile для `pending` старше 10с), admin-реестр `list_admin_payments` (`totals` — succeeded и без тестовых, независимо от фильтров `status`/`is_test`) |
| `core/storage.py` | S3-обёртка над `aioboto3` (`upload_object`/`generate_presigned_get`/`delete_object`/`ensure_bucket`); внутренний vs публичный endpoint для presigned; ошибки S3 → `StorageError` |
| `core/celery_app.py` | Конфигурация Celery (брокер, beat schedule, task-события для мониторинга, `acks_late`, сигнал `task_failure` → structlog; Sentry в воркере) |
| `core/rate_limit.py` | slowapi-`Limiter` (ключ = IP, Redis-хранилище, пороги из ENV) |
| `core/redis.py` | Общий асинхронный Redis-клиент приложения (lockout); ленивый, подменяется fakeredis в тестах |
| `core/sentry.py` | Инициализация Sentry (только при `SENTRY_DSN`, без PII и тел запросов; `EventScrubber(recursive=True)` по `DEFAULT_DENYLIST` + `parameters`/`params`/`push_token` — локальные переменные кадров остаются, значения под этими ключами `[Filtered]`) |
| `core/logging.py` | Конфигурация structlog |

---

## Зависимости (DI)

| Имя | Файл | Описание |
|-----|------|----------|
| `SessionDep` | `api/deps.py` | `AsyncSession` через `Depends` |
| `CurrentUserDep` | `api/deps.py` | Текущий пользователь из JWT (HTTPBearer) |
| `SuperAdminDep` | `api/deps.py` | Текущий пользователь + проверка role=super_admin (403) |

---

## Формат ответов

Все ответы обёрнуты в:

```json
{"data": <payload | null>, "error": <ApiError | null>}
```

`ApiError`: `{"code": "ERROR_CODE", "message": "...", "validation": [...]}`

---

## Утилиты

| Файл | Описание |
|------|----------|
| `utils/geo.py` | Haversine расчёт расстояния, проверка радиуса |
| `utils/money.py` | `format_money(amount_minor, currency)` — сумма для текстов уведомлений: «1 500 ₽», копейки через запятую только если есть, не-RUB — кодом валюты; разделитель тысяч и пробел перед валютой — неразрывные (U+00A0); дробная часть считается двузначной (валюты штрафов — RUB) |
| `utils/request.py` | `get_client_ip` — IP клиента из `X-Forwarded-For` (за Caddy) либо `request.client.host` (для rate-limit и аудита) |

---

## Фоновые задачи (Celery + Redis)

| Файл | Задача | Расписание |
|------|--------|------------|
| `tasks/shifts.py` | `auto_finish_stale_shifts` — org-смены с просроченным `scheduled_end_at` по графику (work_schedules, R4; персональные смены больше НЕ авто-завершаются), `finished_at=scheduled_end_at`, `finish_reason=auto_schedule` (+ аудит `shift.auto_finish`, actor=null) | Каждые 60 сек |
| `tasks/shifts.py` | `auto_finish_stale_pauses` — завершение просроченных пауз (+ аудит `pause.auto_finish`, actor=null) | Каждые 5 мин |
| `tasks/shifts.py` | `finalize_expired_checklist_grace_periods` — терминальная фиксация (`pending`→`incomplete`) обязательных чек-листов завершённых смен, у которых истекло окно `checklist_grace_minutes` (`checklist_grace_period`); кандидаты — по частичному индексу `ix_checklist_instances_pending_required`; переведённые в `incomplete` экземпляры уходят руководителям одним `checklist_incomplete` на смену (`checklist_notifications`, R3) | Каждые 60 сек |
| `tasks/checklist_notifications.py` | `dispatch_checklist_notifications` — **checklist_notifications (R2):** наступившие `pending`-задания пачками по 64 под `FOR UPDATE SKIP LOCKED` (до 50 пачек за запуск), `checklist_reminder` сотруднику / `checklist_overdue` руководителям либо `skipped` с причиной; каждое задание — свой SAVEPOINT, упавшее → `skipped/error`, пачка не останавливается | Каждые 60 сек |
| `tasks/push.py` | `dispatch_push_notifications` — **web_push:** один разбор за раз (advisory-блокировка), `pending`-уведомления пачками по 64 (до 50 за запуск): захват и коммит → `send_each` вне транзакции → ответы FCM по устройствам → планирование повторов; `retry_push_delivery(notification_id, device_ids, attempt, deadline)` — повтор HTTP-ответов FCM 429/500/503 и ошибок без ответа, после которых FCM мог принять сообщение (не по расписанию, `apply_async(countdown=…)`, `acks_late=False`, под той же advisory-блокировкой, до `deadline` = `created_at` + 6 ч) | Каждые 10 с (`expires=30`) |
| `tasks/push.py` | `cleanup_stale_push_devices` — **web_push:** удалить устройства без регистрации 60 дней (`last_seen_at`) | Ежедневно 03:30 UTC |
| `tasks/cleanup.py` | `cleanup_expired_tokens` — очистка протухших токенов/кодов | Ежедневно 03:00 UTC |
| `tasks/cleanup.py` | `cleanup_orphan_files` — удаление файлов-сирот (`is_attached=false`, старше `ORPHAN_FILE_TTL_HOURS`): объект в S3 + строка; батчами (`LIMIT`+`FOR UPDATE SKIP LOCKED`, до 20×500 за запуск); строка `files` удаляется, только если объект в S3 реально удалён (или уже отсутствовал) — при `StorageError` строка остаётся до следующего часового запуска (**checklist_photo_retention**: до этой фичи при `StorageError` строка удалялась всё равно, объект оставался в бакете навсегда) | Ежечасно |
| `tasks/cleanup.py` | `purge_expired_files` — **storage_housekeeping** (заменяет `purge_expired_checklist_photos`): удаляет ОБЪЕКТ S3 (не строку) по трём правилам ПО ОЧЕРЕДИ, каждое со своим счётчиком в логе `files_purged` — `checklist_photo` (`created_at < now − CHECKLIST_PHOTO_RETENTION_DAYS`), `shift_geo_photo` (`created_at < now − SHIFT_GEO_PHOTO_RETENTION_DAYS`, фото старта смены без геопроверки — лицо сотрудника), `deleted_organization` (любая категория, `organization_id` организации с `is_deleted=true AND deleted_at < now − DELETED_ORG_FILE_RETENTION_DAYS`); общий инвариант кандидатов — `is_attached=true AND purged_at IS NULL`. Файл, подходящий под несколько правил, обрабатывается первым же (повторно не выбирается — `purged_at` уже стоит). Каждое правило — свой батч-цикл (до 20×500, `FOR UPDATE SKIP LOCKED`, commit после батча); `retention_days<=0` пропускает правило целиком; `StorageError` в батче останавливает ТОЛЬКО своё правило, остальные продолжают в этом же запуске | Ежедневно 02:00 UTC |
| `tasks/cleanup.py` | `reconcile_storage_objects` — **storage_housekeeping:** сверка «объекты S3 без строки в `files`» (появляются при падении коммита после `put_object` или сбое `delete_file`/`delete_object` — Timeweb S3 lifecycle-правил не даёт). `STORAGE_RECONCILE_ENABLED=false` — no-op, S3 не опрашивается. Иначе постранично (`core/storage.list_objects_page`, continuation token) обходит ТОЛЬКО префиксы `CATEGORY_POLICIES` (`checklist-photos/`/`knowledge-base/`/`shift-geo-photos/`/`avatars/`/`other/` — `db-backups/` и всё вне них не трогает никогда); кандидат — объект старше `ORPHAN_FILE_TTL_HOURS` (защита ещё не закоммиченной загрузки) БЕЗ строки `files` ИЛИ со строкой, но `purged_at IS NOT NULL` (объект пережил удаление); сопоставление с `files` — батчами по `storage_key` (до 1000 ключей на запрос), без полной загрузки таблицы. Предохранитель: кандидатов больше `STORAGE_RECONCILE_MAX_DELETES` за весь запуск — `error` `storage_reconcile_aborted`, не удаляется НИЧЕГО (массовое расхождение = не тот бакет/БД, решает человек, не автоматика). Успешный прогон — `storage_reconciled` (`scanned`/`candidates`/`deleted`/`failed`/`bytes_freed`) | Раз в неделю, вс 04:00 UTC |
| `tasks/subscriptions.py` | `notify_subscription_status` — **tariffs:** `subscription_expiring` за 7/3/1 день (антидубль `last_expiry_notice_days`), `subscription_suspended` однократно (сентинел `0`); получатели owner+admin | Ежедневно 08:00 UTC |

**Инфраструктура:**
- Redis 7 — брокер Celery + хранилище rate-limit (slowapi) и счётчиков lockout
- Celery worker с встроенным Beat (один контейнер); включены task-события (`task_track_started`/`*_send_*_event`) для мониторинга (Flower в проде), `acks_late`, сигнал `task_failure` → structlog (+ Sentry через CeleryIntegration)
- Синхронные DB-сессии для задач (`sync_session_factory` в `database.py`)
- Оба движка (`engine`, `sync_engine`) — с `hide_parameters=True`: значения bind-параметров (FCM-токены, хэши паролей, коды) не попадают в текст `StatementError` и через него в логи и сообщение события Sentry; echo при `DEBUG` тоже без значений. Локальные переменные кадров (в них параметры есть) в Sentry чистит `EventScrubber` (`core/sentry.py`)
- Ещё одно sync-исключение: `services/push.py` (web_push) — его вызывают только Celery-задачи `tasks/push.py`
- Исключение из правила «сервис принимает `AsyncSession`»: `services/checklist_notification.py` (R2–R4) написан на sync `Session` — его вызывают Beat-задачи напрямую, а async-путь (`finalize_shift_checklists`) через `AsyncSession.run_sync` в той же транзакции; async там только планирование R1 (`schedule_jobs_for_instances`)

---

## Логирование

| Файл | Описание |
|------|----------|
| `core/logging.py` | Конфигурация structlog (JSON prod / pretty dev) |

- Все сервисы используют `structlog` через `get_logger()`
- HTTP middleware логирует каждый запрос (method, path, status_code, duration_ms)
- Celery-задачи логируют результаты выполнения

---

## Внешние сервисы

- **Redis** — брокер Celery, хранилище rate-limit (slowapi) и счётчиков блокировки аккаунтов
- **Sentry** — error-tracking бэка (включается при `SENTRY_DSN`; провижининг — `DEPLOY_NOTES.md`)
- **Firebase Cloud Messaging** — push (`web_push`): `firebase-admin` (HTTP v1, `messaging.send_each`), проект `smenka-6995a`; включается при `FIREBASE_CREDENTIALS_B64` (base64 JSON service account, секрет) и `FIREBASE_WEB_VAPID_KEY` (публичный ключ Web Push certificates, отдаётся клиентам); без них push выключен. Доступность `fcm.googleapis.com` с прод-VPS не замерялась
- **SendPulse** — отправка кодов подтверждения по email, REST API (статический API-ключ как Bearer-токен + `/smtp/emails`; включается при `EMAIL_PROVIDER=sendpulse` + кредах; транспорт сменный — `services/email.py`/`email_provider.py`/`email_sendpulse.py`, `httpx`)
- **ЮKassa** — онлайн-оплата подписки (`online_payments`): API v3 (`httpx`, HTTP Basic `shopId`/`secretKey`), включается при `YOOKASSA_ENABLED=true`; `YOOKASSA_MODE=test/live` определяет активную пару кредов и `payments.is_test`; вебхук `POST /billing/yookassa/webhook` принимает уведомления с проверкой IP источника по официальному списку сетей провайдера — `services/yookassa_client.py`/`services/billing.py`

---

## Тестовое окружение

`tests/conftest.py`: схема (`Base.metadata.create_all`) поднимается один раз на
сессию pytest (`test_engine`), `plans`/`billing_periods` сидируются туда же
один раз (`_seed_plans`/`_seed_billing_periods`) — как в проде эти таблицы
живут только миграцией, рантайм их не трогает.

**Изоляция тестов друг от друга — SAVEPOINT, не TRUNCATE.** По умолчанию
`db_session` выдаёт `AsyncSession`, привязанную к выделенному подключению с
реальной внешней транзакцией через `join_transaction_mode="create_savepoint"`
(SQLAlchemy 2.0) — под капотом SAVEPOINT. Код приложения делает собственные
`session.commit()` внутри эндпоинтов — это освобождает и тут же заново
открывает SAVEPOINT, внешнюю транзакцию не трогая, поэтому несколько commit()
за тест работают как обычно. В конце теста внешняя транзакция откатывается
целиком — вместе с ней исчезают и все commit() приложения, база возвращается
в состояние до теста. Тесты, помеченные `@pytest.mark.db_real_commit`
(module-level `pytestmark` в `test_tasks.py`/`test_tariffs.py`/
`test_security_hardening.py`), получают старую схему — реальный commit на
общем пуле подключений плюс TRUNCATE всех таблиц (кроме `plans`/
`billing_periods`) после теста. Причина: они прогоняют Celery-таски через
ОТДЕЛЬНОЕ синхронное подключение (`get_sync_session` патчится на
`sync_test_session_factory`), которое обязано увидеть данные, закоммиченные
тестом, — а чужое подключение никогда не видит чужой SAVEPOINT.

**Параллельный прогон.** Локально — `make test-fast` (pytest-xdist, `-n auto`
по умолчанию, `make test-fast TEST_WORKERS=N` меняет число процессов). Каждый
xdist-воркер получает свою базу (суффикс `PYTEST_XDIST_WORKER`, см.
`TEST_DB_NAME` в `conftest.py`) — иначе воркеры дерутся за одну схему
(параллельные CREATE/DROP TABLE); база создаётся сама при первом обращении
(`_ensure_test_database_exists`). `TEST_DATABASE_URL_SYNC` (используют три
`db_real_commit`-файла выше) вычисляется по тому же правилу — иначе их
sync-подключение под xdist смотрело бы не в ту базу, что `db_session` того же
воркера. `make test` (последовательный, один процесс) не меняется.

В CI (`.github/workflows/checks.yml`) — матрица шардов вместо одной
последовательной задачи: число шардов задаётся одной переменной
(`env.TEST_SHARD_TOTAL`), job `shard-matrix` строит из неё JSON-список для
`strategy.matrix` (GitHub Actions не умеет matrix из числа нативно). Каждый
шард — свой раннер со своим сервис-контейнером Postgres (полная изоляция БД
без доп. кода). Разбиение — round-robin по позиции в уже собранном списке
тестов (`pytest_collection_modifyitems` в `conftest.py`, через
`TEST_SHARD_INDEX`/`TEST_SHARD_TOTAL`), а не по хешу или имени теста: не
зависит от порядка файлов, сам перебалансируется при добавлении/удалении
тестов. `job quality` (линт/формат/типы) идёт отдельно от `job test`, не
дожидаясь тестов. Гейт деплоя не ослаблен — `release.yml` вызывает
`checks.yml` целиком, и его job `checks` зелёный только если зелены ВСЕ job'ы
внутри (`quality` и каждый шард `test`); `strategy.fail-fast: false` — чтобы
видеть все упавшие шарды сразу, на исход гейта не влияет.

---

## Ключевые решения

См. `docs/decisions/` для полных ADR.
# Недельные правила графиков

Таблица `work_schedule_weekly_rules` хранит необязательные переопределения окна
графика по ISO-дню недели (1–7): `is_enabled=false` делает день выходным,
`start_time`/`end_time` задают локальное время. Правила применяются при старте
смены и в `GET .../my-schedules`; созданная смена хранит собственный снимок
планового окна.

`replace_weekly_rules` (`services/work_schedule.py`) заменяет весь набор
правил графика: старые строки удаляются bulk-запросом `DELETE ... WHERE
work_schedule_id = :id` (выполняется как отдельный SQL-запрос сразу, а не
через `session.delete()` на загруженных ORM-объектах), затем новые строки
добавляются через `add_all()` и один `flush()`. Порядок важен: unit of work
SQLAlchemy при одном `flush()` выполняет INSERT раньше DELETE — `session.delete()`
+ `add_all()` в одном flush падал на unique `(work_schedule_id, weekday)` при
повторном сохранении набора, переиспользующего уже сохранённый weekday (ровно
это делает админка при каждом сохранении матрицы) — bug на проде 2026-09-07…13.
Атомарность не пострадала ни до, ни после фикса: DELETE выполняется в той же
сессии/транзакции запроса, коммитит её эндпоинт (`api/v1/work_schedules.py`)
уже после успешного `flush()` — если вставка новых строк упадёт, сессия
закрывается без commit, и DELETE вместе с ней откатывается.
