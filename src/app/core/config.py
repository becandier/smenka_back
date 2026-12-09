from functools import lru_cache
from typing import Annotated

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # App
    app_env: str = "development"
    debug: bool = False
    secret_key: str = "change-me-in-production"  # noqa: S105 — dev-дефолт, в проде из env

    # CORS (origins браузерных клиентов — админка и веб-мобилка; CSV в CORS_ORIGINS, пусто = [])
    # NoDecode отключает JSON-предпарсинг pydantic-settings, чтобы CSV-строка
    # дошла до валидатора ниже как есть.
    cors_origins: Annotated[list[str], NoDecode] = []

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, v: object) -> object:
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v

    # Database
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_user: str = "smenka"
    postgres_password: str = "smenka"  # noqa: S105 — dev-дефолт, в проде из env
    postgres_db: str = "smenka"

    # Auth
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 30

    # Verification
    verification_code_expire_minutes: int = 15
    verification_code_length: int = 4
    verification_code_cooldown_seconds: int = 30
    # Сколько неверных вводов кода допускается, прежде чем код «сжигается».
    max_code_attempts: int = 5

    # Checklists
    # Верхняя граница числа фото на один пункт чек-листа (отдаётся клиенту как
    # max_photos_per_item, чтобы он прятал кнопку при достижении лимита).
    checklist_max_photos_per_item: int = 10
    # checklist_photo_retention / storage_housekeeping: через сколько дней после
    # загрузки (files.created_at) удалять ОБЪЕКТ фото чек-листа из S3 (Celery
    # `purge_expired_files`, ежедневно 02:00 UTC, правило `checklist_photo`).
    # Строка `files`/`checklist_item_photos` не удаляется — только объект.
    # `0` — правило выключено.
    checklist_photo_retention_days: int = 30
    # storage_housekeeping: срок хранения ОБЪЕКТА фото старта смены без
    # геопроверки (`shift_geo_photo`, лицо сотрудника) от `files.created_at` —
    # тот же `purge_expired_files`, правило `shift_geo_photo`. `0` — правило выключено.
    shift_geo_photo_retention_days: int = 90
    # storage_housekeeping: через сколько дней после `organizations.deleted_at`
    # удалять ОБЪЕКТЫ всех файлов организации (любая категория) — `purge_expired_files`,
    # правило `deleted_organization`. `0` — правило выключено.
    deleted_org_file_retention_days: int = 30

    # Rate limiting (slowapi, per-IP). Строки в формате limits: "5/minute;30/hour".
    # Хранилище счётчиков — Redis в проде (см. rate_limit_storage_uri), общий с Celery.
    rate_limit_enabled: bool = True
    # Пусто → берётся redis_url. В тестах переопределяется на "memory://".
    rate_limit_storage_uri: str = ""
    login_rate_limit: str = "5/minute;30/hour"
    verify_rate_limit: str = "10/minute;50/hour"
    resend_rate_limit: str = "3/minute;10/hour"
    register_rate_limit: str = "5/minute;20/hour"
    oauth_login_rate_limit: str = "5/minute;30/hour"

    # Account lockout (Redis, ключ по email). После N неудачных логинов —
    # блокировка на account_lockout_minutes (TTL ключа).
    max_login_failures: int = 10
    account_lockout_minutes: int = 15

    # S3 / file storage (dev = MinIO, prod = managed S3; см. docs/tasks/file_storage).
    # Один контракт, разные бэкенды — переезд = смена env, без правок кода.
    # endpoint для SDK (внутренний адрес); пусто = AWS default endpoint.
    s3_endpoint_url: str = ""
    # хост в presigned URL (открывается с устройства клиента); пусто = s3_endpoint_url.
    s3_public_endpoint_url: str = ""
    s3_region: str = "us-east-1"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_bucket: str = "smenka-files"
    s3_use_ssl: bool = False
    # path-style адресация (нужно MinIO; для AWS — virtual-hosted).
    s3_force_path_style: bool = True
    # TTL presigned GET URL (короткий — клиент обновляет через GET /files/{id}).
    s3_presign_expire_seconds: int = 3600
    # Глобальный потолок размера загрузки (≥ максимума per-category политики).
    max_upload_size_mb: int = 50
    # Возраст удаления непривязанных файлов-сирот (Celery cleanup_orphan_files).
    orphan_file_ttl_hours: int = 24
    # storage_housekeeping: сверка "объекты S3 без строки в files"
    # (Celery `reconcile_storage_objects`, еженедельно вс 04:00 UTC).
    # `false` — задача выходит сразу же, S3 не опрашивается.
    storage_reconcile_enabled: bool = False
    # Предохранитель: если кандидатов на удаление в одном запуске больше этого
    # числа — не удалять НИЧЕГО (массовое расхождение = ошибка конфигурации,
    # не тот бакет/БД, а не мусор — решает человек).
    storage_reconcile_max_deletes: int = 1000

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Celery
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/1"

    # Sentry (error tracking). Пустой DSN = Sentry полностью выключен (dev/CI).
    sentry_dsn: str = ""
    sentry_environment: str = ""  # пусто → app_env
    sentry_release: str = ""  # версия образа/коммит, передаётся ENV при сборке
    sentry_traces_sample_rate: float = 0.0

    # Отправка кодов подтверждения письмом (smtp_email). Транспорт — сменный:
    # активная реализация выбирается `email_provider` (см. services/email.py —
    # Protocol EmailProvider + фабрика _PROVIDERS). Третий провайдер подряд
    # (Яндекс-SMTP → Loops → SendPulse) — переезд не должен трогать вызывающий код.
    # "none" (или неизвестное значение) = отправка выключена (dev/CI): код
    # возвращается в ответе и логах, письмо не шлётся.
    email_provider: str = "sendpulse"

    # SendPulse (REST API — статический API-ключ, /smtp/emails). Ключ выдаётся
    # в личном кабинете SendPulse в формате `sp_apikey_<64 hex>` и передаётся
    # напрямую как Bearer-токен — обмена на access-токен нет (подтверждено
    # живым запросом с прод-сервера).
    sendpulse_api_key: str = ""
    sendpulse_from_email: str = ""
    sendpulse_from_name: str = "Smenka"
    # Таймаут HTTP-запроса к SendPulse (сек) — чтобы зависший провайдер не держал запрос.
    sendpulse_timeout_seconds: int = 10

    # ЮKassa (online_payments) — онлайн-оплата подписки. `yookassa_enabled=False`
    # (дефолт) полностью выключает фичу: эндпоинты `billing/*` отдают
    # `BILLING_DISABLED` 503, кнопки в админке скрыты. `yookassa_mode` определяет,
    # какая пара shopId/secretKey активна, и проставляется в `payments.is_test`
    # (`live` → False, иначе True — тестовый магазин продлевает подписку по-настоящему,
    # но помечается тестовым и не считается в MRR/реестре выручки).
    yookassa_enabled: bool = False
    yookassa_mode: str = "test"
    yookassa_shop_id: str = ""
    yookassa_secret_key: str = ""
    yookassa_return_url_base: str = ""
    # Потолок одного платежа в копейках (100 000 ₽ по умолчанию) — страховка от
    # отказа на стороне лимита магазина ЮKassa (100 000 ₽/мес на оборот тестового
    # магазина).
    billing_max_payment_minor: int = 10_000_000

    # web_push — push через Firebase Cloud Messaging (HTTP v1, `firebase-admin`).
    # `FIREBASE_CREDENTIALS_B64` — base64 от JSON service account проекта Firebase
    # (секрет, читают api и worker). Пусто или невалидно — push выключен: уведомления
    # помечаются `push_status='skipped'`, `GET /push/config` отдаёт `enabled: false`.
    firebase_credentials_b64: str = ""
    # Публичный ключ «Web Push certificates» из консоли Firebase (не секрет: отдаётся
    # клиентам через `GET /push/config`). Без него клиенты не подписываются.
    firebase_web_vapid_key: str = ""

    @property
    def email_enabled(self) -> bool:
        """Отправка писем включена, когда выбран провайдер и заданы его креды.

        Иначе (провайдер "none", неизвестное значение или пустые креды) — dev/CI-режим:
        код возвращается в ответе, письмо не шлётся.
        """
        if self.email_provider == "sendpulse":
            return bool(self.sendpulse_api_key and self.sendpulse_from_email)
        return False

    @property
    def s3_public_endpoint(self) -> str:
        """Хост для генерации presigned URL. Падает на внутренний endpoint,
        если публичный не задан (в managed-S3 оба совпадают)."""
        return self.s3_public_endpoint_url or self.s3_endpoint_url

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def database_url_sync(self) -> str:
        return (
            f"postgresql://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @model_validator(mode="after")
    def _guard_production_secret(self) -> "Settings":
        # В проде запрещаем дефолтный SECRET_KEY (делегировано из devops-трека).
        if self.app_env == "production" and self.secret_key in (
            "",
            "change-me-in-production",
        ):
            msg = (
                "SECRET_KEY must be set to a non-default value in production "
                "(generate: openssl rand -hex 32)"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _guard_production_email(self) -> "Settings":
        # Без настроенной отправки писем код подтверждения возвращается прямо в
        # ответе `POST /auth/register` (dev/CI-режим, см. `email_enabled`) — в проде
        # это дало бы подтвердить чужой email (oauth_unverified_link).
        if self.app_env == "production" and not self.email_enabled:
            msg = (
                "Email sending must be configured in production: EMAIL_PROVIDER=sendpulse "
                "with SENDPULSE_API_KEY and SENDPULSE_FROM_EMAIL set"
            )
            raise ValueError(msg)
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
