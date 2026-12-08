"""Firebase Admin SDK для push (`web_push`): учётные данные, приложение, отправка.

Единственная точка, которая трогает `firebase_admin`: тесты мокают
`firebase_admin.messaging.send_each`, остальной код работает через функции модуля.

- `FIREBASE_CREDENTIALS_B64` пуст или невалиден — push выключен (P4). Невалидные
  данные не роняют старт api/worker: пишется `error` без содержимого секрета.
- Приложение Firebase создаётся лениво при первом обращении (без сети: токен
  OAuth запрашивается при первой отправке). Worker при старте только проверяет
  учётные данные и не создаёт приложение до fork дочерних процессов.
"""

import base64
import functools
import json
import threading
from typing import Any, Literal

import firebase_admin
from firebase_admin import credentials, messaging
from google.auth.transport import requests as google_requests

from src.app.core.config import get_settings
from src.app.core.logging import get_logger

logger = get_logger(__name__)

# Имя приложения Firebase: не `[DEFAULT]`, чтобы не пересечься с чужой
# инициализацией в том же процессе.
APP_NAME = "smenka-push"
# Таймаут HTTP-запроса к FCM. Дефолт SDK — 120 с: зависший FCM держал бы воркер.
FCM_HTTP_TIMEOUT_SECONDS = 10

CredentialsStatus = Literal["ok", "missing", "invalid"]


class PushCredentialsError(Exception):
    """Учётные данные Firebase не разобрались. Текст — причина без содержимого секрета."""


_lock = threading.Lock()
_app: Any = None
# `FIREBASE_CREDENTIALS_B64`, из которого создано `_app` (`None` — ещё не создавали).
_app_raw: str | None = None


def _load_credentials(raw: str) -> Any:
    """base64 → JSON service account → `credentials.Certificate`; `None` — данных нет.

    Пробелы и переводы строк внутри base64 отбрасываются: `base64` на Linux по
    умолчанию переносит строки через 76 символов."""
    compact = "".join(raw.split())
    if not compact:
        return None
    try:
        info = json.loads(base64.b64decode(compact, validate=True))
    except ValueError as exc:  # binascii.Error, JSONDecodeError, UnicodeDecodeError
        raise PushCredentialsError("not_base64_json") from exc
    if not isinstance(info, dict):
        raise PushCredentialsError("not_json_object")
    try:
        return credentials.Certificate(info)
    except Exception as exc:  # ValueError и ошибки разбора ключа внутри google-auth
        raise PushCredentialsError("invalid_service_account") from exc


def credentials_status() -> CredentialsStatus:
    """Проверка учётных данных без создания приложения Firebase."""
    try:
        cred = _load_credentials(get_settings().firebase_credentials_b64)
    except PushCredentialsError:
        return "invalid"
    return "missing" if cred is None else "ok"


def _init_app(raw: str) -> Any:
    try:
        cred = _load_credentials(raw)
    except PushCredentialsError as exc:
        logger.error("push_credentials_invalid", reason=str(exc))
        return None
    if cred is None:
        return None
    try:
        return firebase_admin.initialize_app(
            cred, {"httpTimeout": FCM_HTTP_TIMEOUT_SECONDS}, name=APP_NAME
        )
    except Exception as exc:
        logger.error("push_app_init_failed", error_type=type(exc).__name__)
        return None


def get_firebase_app() -> Any:
    """Приложение Firebase или `None`, если push выключен. Кэшируется на процесс и
    пересоздаётся, если поменялся `FIREBASE_CREDENTIALS_B64`: в проде настройки
    неизменны, в тестах их подменяют фикстуры."""
    global _app, _app_raw
    raw = get_settings().firebase_credentials_b64
    with _lock:
        if raw != _app_raw:
            if _app is not None:
                firebase_admin.delete_app(_app)
            _app = _init_app(raw)
            _app_raw = raw
        return _app


def push_enabled() -> bool:
    return get_firebase_app() is not None


def web_push_config() -> tuple[bool, str | None]:
    """`(enabled, web_vapid_key)` для `GET /push/config`: включено, когда есть и
    учётные данные, и VAPID-ключ. Ключ отдаётся только при `enabled`."""
    vapid_key = get_settings().firebase_web_vapid_key.strip()
    enabled = bool(vapid_key) and push_enabled()
    return enabled, (vapid_key if enabled else None)


def log_push_status(component: str) -> None:
    """Один раз при старте процесса: предупредить, если push выключен."""
    status = credentials_status()
    if status != "ok":
        logger.warning("push_disabled", component=component, reason=f"credentials_{status}")
    elif not get_settings().firebase_web_vapid_key.strip():
        logger.warning("push_web_vapid_key_missing", component=component)
    else:
        logger.info("push_enabled", component=component)


def ensure_access_token() -> None:
    """Обновить OAuth-токен до отправки, если он истёк или истекает в ближайшие
    ~4 мин (`valid` в google-auth). Иначе его обновлял бы каждый поток `send_each`, и
    сбой обновления в одном потоке уронил бы вызов, часть сообщений которого уже
    ушла: пачка стала бы «упала целиком», а возврат в `pending` — дублем. Здесь сбой
    (OAuth, сеть, отозванный ключ) случается до первого сообщения — исключением.

    Не `credential.get_access_token()`: он обновляет токен всегда, то есть ходил бы
    в OAuth на каждую пачку. Таймаут — как у FCM, а не 120 с по умолчанию google-auth."""
    app = get_firebase_app()
    if app is None:
        msg = "push is disabled: no Firebase credentials"
        raise RuntimeError(msg)
    google_credential = app.credential.get_credential()
    if not google_credential.valid:
        request = functools.partial(google_requests.Request(), timeout=FCM_HTTP_TIMEOUT_SECONDS)
        google_credential.refresh(request)


def send_each(messages: list[Any]) -> Any:
    """Отправить до 500 сообщений (`messaging.send_each`, HTTP v1). Ошибки по
    отдельным сообщениям — в `BatchResponse.responses[i].exception`; исключение
    означает сбой всей пачки (например, не удалось получить OAuth-токен)."""
    app = get_firebase_app()
    if app is None:
        msg = "push is disabled: no Firebase credentials"
        raise RuntimeError(msg)
    return messaging.send_each(messages, app=app)
