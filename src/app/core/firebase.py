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
import json
import threading
from typing import Any, Literal

import firebase_admin
from firebase_admin import credentials, messaging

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
    """Учётные данные Firebase не разобрались. `reason` — без содержимого секрета."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_lock = threading.Lock()
_app: Any = None
_initialized = False


def _load_credentials(raw: str) -> Any:
    """base64 → JSON service account → `credentials.Certificate`.

    Пробелы и переводы строк внутри base64 отбрасываются: `base64` на Linux по
    умолчанию переносит строки через 76 символов."""
    compact = "".join(raw.split())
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
    raw = get_settings().firebase_credentials_b64
    if not raw.strip():
        return "missing"
    try:
        _load_credentials(raw)
    except PushCredentialsError:
        return "invalid"
    return "ok"


def _init_app() -> Any:
    raw = get_settings().firebase_credentials_b64
    if not raw.strip():
        return None
    try:
        cred = _load_credentials(raw)
    except PushCredentialsError as exc:
        logger.error("push_credentials_invalid", reason=exc.reason)
        return None
    try:
        return firebase_admin.initialize_app(
            cred, {"httpTimeout": FCM_HTTP_TIMEOUT_SECONDS}, name=APP_NAME
        )
    except Exception as exc:
        logger.error("push_app_init_failed", error_type=type(exc).__name__)
        return None


def get_firebase_app() -> Any:
    """Приложение Firebase или `None`, если push выключен. Результат кэшируется на
    процесс; сбросить — `reset_firebase_app()`."""
    global _app, _initialized
    with _lock:
        if not _initialized:
            _app = _init_app()
            _initialized = True
        return _app


def reset_firebase_app() -> None:
    """Забыть приложение: следующий вызов `get_firebase_app` перечитает настройки."""
    global _app, _initialized
    with _lock:
        if _app is not None:
            firebase_admin.delete_app(_app)
        _app = None
        _initialized = False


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


def send_each(messages: list[Any]) -> Any:
    """Отправить до 500 сообщений (`messaging.send_each`, HTTP v1). Ошибки по
    отдельным сообщениям — в `BatchResponse.responses[i].exception`; исключение
    означает сбой всей пачки (например, не удалось получить OAuth-токен)."""
    app = get_firebase_app()
    if app is None:
        msg = "push is disabled: no Firebase credentials"
        raise RuntimeError(msg)
    return messaging.send_each(messages, app=app)
