"""Отправка push по уведомлениям ленты через FCM (`web_push`, P1–P8).

Конвейер одной пачки (Beat-задача `dispatch_push_notifications`,
`tasks/push.py`):

1. `claim_pending` — транзакция захвата: до `PUSH_BATCH_SIZE` уведомлений
   `push_status='pending'` под `FOR UPDATE SKIP LOCKED`, переход в `sent`/`skipped`
   и подготовка сообщений. Коммит до сети: строки уведомлений не держатся
   заблокированными, пока идёт HTTP к FCM (иначе `POST /notifications/{id}/read`
   ждал бы таймаута FCM). Каждое уведомление — свой SAVEPOINT: сбой подготовки
   одного помечает его `skipped` и не останавливает пачку.
2. `send_deliveries` — HTTP к FCM вне транзакции, `send_each` пачками из целых
   уведомлений. Если `send_each` упал целиком (OAuth, сеть, учётные данные),
   отправка останавливается, а неотправленные уведомления `release_claims`
   возвращает в `pending` — их повторит следующий проход в пределах 6 ч.
3. `apply_results` — короткая транзакция по устройствам: удаление мёртвых токенов,
   `failure_count`/`last_error_at`, `last_success_at`; набор пар для повтора с
   бэкоффом. Временные ошибки устройство не удаляют.

Видны только закоммиченные уведомления (P1): Beat читает их своей транзакцией,
откаченная транзакция создателя push не даёт. Уведомление переходит из `pending`
один раз, поэтому push уходит не больше одного раза (P2); сбой воркера между
захватом и отправкой теряет push, а не дублирует его.

Код синхронный (Celery); все timestamps — UTC.
"""

import enum
import json
import traceback
import uuid
import warnings
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import groupby
from typing import Any

from firebase_admin import exceptions as fb_exceptions
from firebase_admin import messaging
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from src.app.core import firebase
from src.app.core.logging import get_logger
from src.app.models.notification import Notification, NotificationPushStatus
from src.app.models.push_device import PushDevice

logger = get_logger(__name__)

# Пачка захвата: каждое уведомление — свой SAVEPOINT, а свыше 64 подтранзакций в
# транзакции PostgreSQL переполняет кэш subxid в снапшотах (как в
# `checklist_notification.DISPATCH_BATCH_SIZE`).
PUSH_BATCH_SIZE = 64
# P3: старше — `skipped` без отправки; столько же живёт сообщение в FCM (TTL).
PUSH_MAX_AGE = timedelta(hours=6)
PUSH_TTL_SECONDS = int(PUSH_MAX_AGE.total_seconds())
# P5: лимит FCM — 4096 байт. Бюджет на JSON поля `data` меньше: FCM оборачивает
# data в свой JSON для web push (`from`, `priority`, `fcmMessageId`, ~150 байт), а
# шифрование aes128gcm добавляет ~100 байт.
MAX_DATA_BYTES = 3584
# Сообщений на вызов `messaging.send_each` (предел SDK — 500). SDK шлёт их пулом
# потоков по потоку на сообщение: 100 ограничивает всплеск потоков и соединений
# к FCM в процессе воркера.
FCM_MAX_MESSAGES_PER_CALL = 100
# Устройство, которое не регистрировалось дольше, удаляет плановая очистка
# (`cleanup_stale_push_devices`). Клиенты регистрируются при каждом запуске, живые
# устройства обновляют `last_seen_at`.
PUSH_DEVICE_MAX_IDLE = timedelta(days=60)
# P7: задержки повторов (с) после временной ошибки FCM. ≤ 30 мин: отложенная
# задача с `acks_late` в Redis-брокере переотдаётся по `visibility_timeout`
# (1 ч), более долгая задержка дала бы дубль повтора. Сумма ~1,5 ч — в пределах
# TTL; повтор, который вышел бы за 6 ч от создания уведомления, не планируется.
RETRY_COUNTDOWNS = (60, 300, 900, 1800, 1800)

# P6: у этих типов push схлопывается по смене, у остальных — по уведомлению.
_SHIFT_TAG_PREFIXES = ("checklist_", "shift_")
_ELLIPSIS = "…"


@dataclass(frozen=True, slots=True)
class Delivery:
    """Одно сообщение FCM: уведомление → устройство."""

    notification_id: uuid.UUID
    notification_created_at: datetime
    device_id: uuid.UUID
    message: Any  # messaging.Message


class Outcome(enum.StrEnum):
    success = "success"
    remove = "remove"  # токен мёртв: удалить устройство
    transient = "transient"  # временная ошибка FCM: failure_count += 1, повтор
    # `send_each` упал целиком при повторе (`retry_push_delivery`): следующий повтор,
    # устройство не трогается. В проходе Beat такие уведомления возвращаются в
    # `pending` (`release_claims`).
    batch_failed = "batch_failed"
    auth_error = "auth_error"  # учётные данные/конфигурация: только лог
    failed = "failed"  # прочие ошибки: лог, без повтора


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    delivery: Delivery
    outcome: Outcome
    error_type: str | None = None
    error_code: str | None = None


@dataclass(slots=True)
class SendReport:
    """Итог `send_deliveries`. `unsent` — сообщения, которые не ушли из-за сбоя
    `send_each` целиком (`error`): пачка, на которой он случился, и все следующие."""

    results: list[DeliveryResult] = field(default_factory=list)
    unsent: list[Delivery] = field(default_factory=list)
    error: BaseException | None = None


@dataclass(slots=True)
class ClaimResult:
    processed: int = 0
    sent: int = 0
    skipped: int = 0
    errors: int = 0
    deliveries: list[Delivery] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class RetryTarget:
    notification_created_at: datetime
    device_ids: tuple[uuid.UUID, ...]


@dataclass(slots=True)
class ApplyResult:
    success: int = 0
    removed: int = 0
    transient: int = 0
    auth_errors: int = 0
    failed: int = 0
    retries: dict[uuid.UUID, RetryTarget] = field(default_factory=dict)


# ─── Сообщение (P5, P6) ──────────────────────────────────────────────────────


def push_tag(notification: Notification) -> str:
    """Ключ схлопывания: повтор по тому же событию заменяет предыдущий push.

    Типы чек-листов и смен — `<type>:<payload.shift_id>`, остальные (и эти типы
    без `shift_id` в payload) — `<type>:<notification_id>`."""
    payload = notification.payload if isinstance(notification.payload, dict) else {}
    shift_id = payload.get("shift_id")
    by_shift = notification.type.startswith(_SHIFT_TAG_PREFIXES)
    if by_shift and isinstance(shift_id, str) and shift_id:
        return f"{notification.type}:{shift_id}"
    return f"{notification.type}:{notification.id}"


def _iso_utc(value: datetime) -> str:
    # Тот же вид, что у `created_at` в `GET /notifications` (pydantic: `Z` для UTC).
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _data_size(data: dict[str, str]) -> int:
    return len(_json(data).encode())


def _shrink(text: str, overflow: int) -> str:
    """Укоротить строку минимум на `overflow` байт UTF-8, с многоточием в конце."""
    raw = text.removesuffix(_ELLIPSIS).encode()
    keep = len(raw) - overflow - len(_ELLIPSIS.encode())
    if keep <= 0:
        return ""
    return raw[:keep].decode("utf-8", errors="ignore") + _ELLIPSIS


def fit_data(data: dict[str, str]) -> dict[str, str]:
    """Уложить `data` в `MAX_DATA_BYTES`: сначала `payload` → `{}` (клиент дочитает
    уведомление по `GET /notifications/{id}`), затем, если и этого мало, укоротить
    `body`, в крайнем случае `title`."""
    if _data_size(data) <= MAX_DATA_BYTES:
        return data
    fitted = {**data, "payload": "{}"}
    for key in ("body", "title"):
        while (overflow := _data_size(fitted) - MAX_DATA_BYTES) > 0 and fitted[key]:
            fitted[key] = _shrink(fitted[key], overflow)
    return fitted


def build_data(notification: Notification) -> dict[str, str]:
    """Поля data-сообщения FCM. Все значения — строки (требование FCM)."""
    return fit_data(
        {
            "notification_id": str(notification.id),
            "type": notification.type,
            "title": notification.title,
            "body": notification.body or "",
            "organization_id": (
                str(notification.organization_id) if notification.organization_id else ""
            ),
            "payload": _json(notification.payload if notification.payload is not None else {}),
            "tag": push_tag(notification),
            "created_at": _iso_utc(notification.created_at),
        }
    )


def build_message(token: str, data: dict[str, str]) -> Any:
    """Только data, без блока `notification`: показывать ли push, решает клиент.

    Адресация — `token` (registration token из `getToken`). В firebase-admin 7.8
    `Message.token` помечен устаревшим в пользу `fid` (Firebase Installation ID), но
    FID-регистрация клиентов вне scope `web_push`, а HTTP v1 по-прежнему принимает
    `token`. Предупреждение глушится точечно, чтобы не засорять логи воркера."""
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore", message="Message.token is deprecated", category=DeprecationWarning
        )
        return messaging.Message(
            token=token,
            data=data,
            webpush=messaging.WebpushConfig(
                headers={"TTL": str(PUSH_TTL_SECONDS), "Urgency": "high"},
            ),
        )


def _deliveries_for(notification: Notification, devices: Iterable[PushDevice]) -> list[Delivery]:
    data = build_data(notification)
    return [
        Delivery(
            notification_id=notification.id,
            notification_created_at=notification.created_at,
            device_id=device.id,
            message=build_message(device.token, data),
        )
        for device in devices
    ]


# ─── Захват (P1–P4, P8) ──────────────────────────────────────────────────────


def _devices_by_user(
    session: Session, user_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[PushDevice]]:
    result: dict[uuid.UUID, list[PushDevice]] = defaultdict(list)
    ids = set(user_ids)
    if not ids:
        return result
    for device in session.execute(
        select(PushDevice).where(PushDevice.user_id.in_(ids)).order_by(PushDevice.created_at)
    ).scalars():
        result[device.user_id].append(device)
    return result


def is_stale(created_at: datetime, now: datetime) -> bool:
    return created_at < now - PUSH_MAX_AGE


def claim_pending(
    session: Session,
    *,
    enabled: bool,
    now: datetime | None = None,
    limit: int = PUSH_BATCH_SIZE,
) -> ClaimResult:
    """Захватить пачку `pending`-уведомлений и подготовить сообщения. Не коммитит.

    Переходы: push выключен (P4) или уведомление старше 6 ч (P3) → `skipped`; у
    получателя нет устройств → `skipped`; иначе `sent` и по сообщению на каждое
    устройство получателя, обоих приложений (P8)."""
    now = now or datetime.now(UTC)
    notifications = list(
        session.execute(
            select(Notification)
            .where(Notification.push_status == NotificationPushStatus.pending)
            .order_by(Notification.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    result = ClaimResult(processed=len(notifications))
    if not notifications:
        return result

    devices = (
        _devices_by_user(
            session, (n.user_id for n in notifications if not is_stale(n.created_at, now))
        )
        if enabled
        else {}
    )
    for notification in notifications:
        # Идентификатор — до SAVEPOINT: после его отката объект истекает, а для
        # лога и пометки нужно значение без похода в БД.
        notification_id = notification.id
        try:
            with session.begin_nested():
                deliveries = _claim_one(notification, devices, enabled=enabled, now=now)
        except Exception as exc:
            result.errors += 1
            logger.error(
                "push_notification_failed",
                notification_id=str(notification_id),
                **error_fields(exc),
            )
            if _mark_skipped(session, notification, now, notification_id=notification_id):
                result.skipped += 1
            continue
        if deliveries:
            result.sent += 1
            result.deliveries.extend(deliveries)
        else:
            result.skipped += 1

    session.flush()
    return result


def _claim_one(
    notification: Notification,
    devices: dict[uuid.UUID, list[PushDevice]],
    *,
    enabled: bool,
    now: datetime,
) -> list[Delivery]:
    notification.push_processed_at = now
    recipients = devices.get(notification.user_id, [])
    if not enabled or is_stale(notification.created_at, now) or not recipients:
        notification.push_status = NotificationPushStatus.skipped
        return []
    deliveries = _deliveries_for(notification, recipients)
    notification.push_status = NotificationPushStatus.sent
    return deliveries


def _mark_skipped(
    session: Session, notification: Notification, now: datetime, *, notification_id: uuid.UUID
) -> bool:
    """Пометить упавшее уведомление `skipped` вторым SAVEPOINT. Если и это не
    удалось — оно остаётся `pending` и повторится следующим тиком (до 6 ч), а пачка
    продолжает обрабатываться."""
    try:
        with session.begin_nested():
            notification.push_status = NotificationPushStatus.skipped
            notification.push_processed_at = now
    except Exception as exc:
        logger.error(
            "push_notification_mark_failed",
            notification_id=str(notification_id),
            **error_fields(exc),
        )
        return False
    return True


# ─── Отправка и ответы FCM (P5, P7) ──────────────────────────────────────────


def _is_invalid_token(exc: Any) -> bool:
    """`INVALID_ARGUMENT` с пометкой о неверном токене: нарушение поля
    `message.token` в деталях ответа (google.rpc.BadRequest) или текст FCM
    «The registration token is not a valid FCM registration token»."""
    response = getattr(exc, "http_response", None)
    if response is not None:
        try:
            body = response.json()
        except Exception:
            body = None
        error = body.get("error") if isinstance(body, dict) else None
        details = error.get("details") if isinstance(error, dict) else None
        for detail in details if isinstance(details, list) else []:
            violations = detail.get("fieldViolations") if isinstance(detail, dict) else None
            for violation in violations if isinstance(violations, list) else []:
                if isinstance(violation, dict) and violation.get("field") == "message.token":
                    return True
    return "registration token" in str(exc).lower()


def classify(exc: BaseException | None) -> Outcome:
    """Исход отправки по исключению из `SendResponse.exception` (`None` — успех).

    Порядок проверок важен: `SenderIdMismatchError` — подкласс
    `PermissionDeniedError`, `ThirdPartyAuthError` — `UnauthenticatedError`,
    `QuotaExceededError` — `ResourceExhaustedError`."""
    if exc is None:
        return Outcome.success
    if isinstance(exc, messaging.UnregisteredError | messaging.SenderIdMismatchError):
        return Outcome.remove
    if isinstance(exc, fb_exceptions.InvalidArgumentError):
        return Outcome.remove if _is_invalid_token(exc) else Outcome.failed
    if isinstance(
        exc,
        fb_exceptions.ResourceExhaustedError
        | fb_exceptions.UnavailableError
        | fb_exceptions.InternalError
        | fb_exceptions.DeadlineExceededError
        | fb_exceptions.UnknownError,
    ):
        return Outcome.transient
    if isinstance(exc, fb_exceptions.UnauthenticatedError | fb_exceptions.PermissionDeniedError):
        return Outcome.auth_error
    return Outcome.failed


def _result(delivery: Delivery, outcome: Outcome, exc: BaseException | None) -> DeliveryResult:
    if exc is None:
        return DeliveryResult(delivery, outcome)
    code = getattr(exc, "code", None)
    return DeliveryResult(
        delivery,
        outcome,
        error_type=type(exc).__name__,
        error_code=code if isinstance(code, str) else None,
    )


def chunk_deliveries(deliveries: Sequence[Delivery]) -> list[list[Delivery]]:
    """Пачки для `send_each` не больше `FCM_MAX_MESSAGES_PER_CALL` сообщений из
    целых уведомлений: сбой пачки целиком возвращает уведомление в `pending`, и
    часть его сообщений не должна при этом уже уйти. Сообщения одного уведомления
    идут подряд (так их собирает `claim_pending`); уведомление больше лимита
    (не бывает: устройств не больше 10) уходит отдельной пачкой."""
    chunks: list[list[Delivery]] = []
    current: list[Delivery] = []
    for _, group in groupby(deliveries, key=lambda d: d.notification_id):
        items = list(group)
        if current and len(current) + len(items) > FCM_MAX_MESSAGES_PER_CALL:
            chunks.append(current)
            current = []
        current.extend(items)
    if current:
        chunks.append(current)
    return chunks


def send_deliveries(deliveries: Sequence[Delivery]) -> SendReport:
    """Отправить сообщения пачками `send_each` (`chunk_deliveries`). Исключение из
    `send_each` — сбой всей пачки (OAuth, сеть, учётные данные: SDK оборачивает их
    в `UnknownError`) — останавливает отправку: следующие пачки упали бы так же.
    Логирует вызывающий — один раз за проход."""
    report = SendReport()
    chunks = chunk_deliveries(deliveries)
    for index, chunk in enumerate(chunks):
        try:
            batch = firebase.send_each([d.message for d in chunk])
            responses = list(batch.responses)
            if len(responses) != len(chunk):
                msg = "FCM batch response size mismatch"
                raise RuntimeError(msg)
        except Exception as exc:
            report.error = exc
            report.unsent = [d for rest in chunks[index:] for d in rest]
            return report
        for delivery, response in zip(chunk, responses, strict=True):
            error = None if response.success else response.exception
            if error is None and not response.success:
                error = RuntimeError("FCM response without message id")
            report.results.append(_result(delivery, classify(error), error))
    return report


def release_claims(session: Session, notification_ids: Iterable[uuid.UUID]) -> int:
    """Вернуть в `pending` уведомления, push которых не ушёл из-за сбоя `send_each`
    целиком: захват пометил их `sent` до сети. Их повторит следующий проход, а
    старше 6 ч он пометит `skipped` (P3). Не коммитит."""
    ids = set(notification_ids)
    if not ids:
        return 0
    result = session.execute(
        update(Notification)
        .where(
            Notification.id.in_(ids),
            Notification.push_status == NotificationPushStatus.sent,
        )
        .values(push_status=NotificationPushStatus.pending, push_processed_at=None)
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def apply_results(
    session: Session, results: Sequence[DeliveryResult], *, now: datetime | None = None
) -> ApplyResult:
    """Применить ответы FCM к устройствам (P7). Не коммитит.

    По устройству за прогон: есть ответ о самом токене (`UNREGISTERED`, неверный
    токен, `SENDER_ID_MISMATCH`) — удалить; есть успех — `last_success_at`,
    `failure_count = 0`; иначе есть временная ошибка — `failure_count += 1` и
    `last_error_at` (один раз за прогон, для мониторинга). Временные ошибки
    устройство не удаляют: минутный сбой FCM не должен снести устройства всех
    пользователей.

    Повтор планируется на каждое сообщение с временной ошибкой, если устройство
    не удалено, — в том числе когда другое сообщение на это устройство в том же
    прогоне прошло. Ошибки учётных данных пишутся одним `error` на прогон, без
    повторов и без счётчика устройств."""
    now = now or datetime.now(UTC)
    applied = ApplyResult()
    outcomes: dict[uuid.UUID, set[Outcome]] = defaultdict(set)
    for item in results:
        outcomes[item.delivery.device_id].add(item.outcome)

    remove = {d for d, o in outcomes.items() if Outcome.remove in o}
    success = {d for d, o in outcomes.items() if Outcome.success in o} - remove
    transient = {d for d, o in outcomes.items() if Outcome.transient in o} - remove - success

    if remove:
        session.execute(
            delete(PushDevice)
            .where(PushDevice.id.in_(remove))
            .execution_options(synchronize_session=False)
        )
        for device_id in remove:
            logger.info("push_device_removed", device_id=str(device_id), reason="invalid_token")
    if success:
        session.execute(
            update(PushDevice)
            .where(PushDevice.id.in_(success))
            .values(last_success_at=now, failure_count=0)
            .execution_options(synchronize_session=False)
        )
    if transient:
        session.execute(
            update(PushDevice)
            .where(PushDevice.id.in_(transient))
            .values(failure_count=PushDevice.failure_count + 1, last_error_at=now)
            .execution_options(synchronize_session=False)
        )
    applied.removed = len(remove)

    retry_devices: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    retry_created_at: dict[uuid.UUID, datetime] = {}
    auth_errors: list[DeliveryResult] = []
    failures: list[DeliveryResult] = []
    for item in results:
        match item.outcome:
            case Outcome.success:
                applied.success += 1
            case Outcome.transient | Outcome.batch_failed:
                applied.transient += 1
                if item.delivery.device_id not in remove:
                    retry_devices[item.delivery.notification_id].append(item.delivery.device_id)
                    retry_created_at[item.delivery.notification_id] = (
                        item.delivery.notification_created_at
                    )
            case Outcome.auth_error:
                auth_errors.append(item)
            case Outcome.failed:
                failures.append(item)
    applied.auth_errors = len(auth_errors)
    applied.failed = len(failures)
    applied.retries = {
        nid: RetryTarget(retry_created_at[nid], tuple(device_ids))
        for nid, device_ids in retry_devices.items()
    }

    if auth_errors:
        logger.error(
            "push_auth_failed",
            messages=len(auth_errors),
            error_type=auth_errors[0].error_type,
            error_code=auth_errors[0].error_code,
        )
    if failures:
        logger.warning(
            "push_send_failed",
            messages=len(failures),
            error_type=failures[0].error_type,
            error_code=failures[0].error_code,
        )
    session.flush()
    return applied


def delete_stale_devices(session: Session, *, now: datetime | None = None) -> int:
    """Удалить устройства, которые не регистрировались дольше
    `PUSH_DEVICE_MAX_IDLE`. Не коммитит."""
    now = now or datetime.now(UTC)
    result = session.execute(
        delete(PushDevice)
        .where(PushDevice.last_seen_at < now - PUSH_DEVICE_MAX_IDLE)
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


# ─── Повтор после временной ошибки (P7) ──────────────────────────────────────


def retry_countdown(attempt: int, created_at: datetime, now: datetime) -> int | None:
    """Задержка перед повтором номер `attempt` (с 1) или `None`, если повторы
    исчерпаны либо уведомление к моменту повтора устареет (P3)."""
    if attempt < 1 or attempt > len(RETRY_COUNTDOWNS):
        return None
    countdown = RETRY_COUNTDOWNS[attempt - 1]
    if is_stale(created_at, now + timedelta(seconds=countdown)):
        return None
    return countdown


def load_retry(
    session: Session,
    notification_id: uuid.UUID,
    device_ids: Sequence[uuid.UUID],
    *,
    now: datetime | None = None,
) -> list[Delivery]:
    """Сообщения для повтора. Только устройства, которые всё ещё есть и всё ещё
    принадлежат получателю уведомления: токен мог перейти к другому пользователю
    (вход под другим аккаунтом в том же браузере) — чужое уведомление ему не шлём."""
    now = now or datetime.now(UTC)
    notification = session.get(Notification, notification_id)
    if notification is None or is_stale(notification.created_at, now) or not device_ids:
        return []
    devices = (
        session.execute(
            select(PushDevice)
            .where(
                PushDevice.id.in_(set(device_ids)),
                PushDevice.user_id == notification.user_id,
            )
            .order_by(PushDevice.created_at)
        )
        .scalars()
        .all()
    )
    if not devices:
        return []
    return _deliveries_for(notification, devices)


def error_fields(exc: BaseException) -> dict[str, str]:
    """Тип исключения и место — без текста: в нём бывают данные уведомлений."""
    fields = {"error_type": type(exc).__name__}
    code = getattr(exc, "code", None)
    if isinstance(code, str):
        fields["error_code"] = code
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        frame = frames[-1]
        fields["error_at"] = f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}:{frame.name}"
    return fields
