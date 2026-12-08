"""Инициализация Sentry (error-tracking).

Включается только при заданном `SENTRY_DSN`. При пустом DSN Sentry полностью
выключен — dev/CI/тесты работают без сети. PII не отправляется
(`send_default_pii=False`), тела запросов (пароли/коды/токены) не захватываются
(`max_request_body_size="never"`).

Локальные переменные кадров остаются в событиях (`include_local_variables` по
умолчанию) — ради отладки. Значения под ключами из `SCRUBBER_DENYLIST` (дефолтный
список SDK — `token`, `password`, `secret`, `authorization`, … — плюс параметры
SQL и `push_token`) `EventScrubber` заменяет на `[Filtered]` на любой глубине
(`recursive=True`). `event_scrubber` есть в sentry-sdk 2.x; в 3.x его заменил
`data_collection`, при обновлении SDK скраббер нужно перенести.
"""

import sentry_sdk
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber

from src.app.core.config import get_settings
from src.app.core.logging import get_logger

logger = get_logger(__name__)

# `parameters`/`params` — параметры SQL в локальных переменных кадров SQLAlchemy и
# DB-API (`hide_parameters` убирает их только из текста исключения); `push_token` —
# FCM-токен в logout. Сам `token` — в `DEFAULT_DENYLIST`.
SCRUBBER_DENYLIST = [*DEFAULT_DENYLIST, "parameters", "params", "push_token"]


def build_event_scrubber() -> EventScrubber:
    return EventScrubber(recursive=True, denylist=SCRUBBER_DENYLIST)


def init_sentry() -> None:
    """Инициализировать Sentry, если задан DSN. Иначе — no-op."""
    settings = get_settings()
    if not settings.sentry_dsn:
        return

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment or settings.app_env,
        release=settings.sentry_release or None,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        send_default_pii=False,
        max_request_body_size="never",
        event_scrubber=build_event_scrubber(),
    )
    logger.info(
        "sentry_initialized",
        environment=settings.sentry_environment or settings.app_env,
    )
