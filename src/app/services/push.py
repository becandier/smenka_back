"""Отправка push по уведомлениям ленты через FCM (`web_push`, P1–P8).

Конвейер одной пачки (Beat-задача `dispatch_push_notifications`,
`tasks/push.py`):

1. `claim_pending` — транзакция захвата: до `PUSH_BATCH_SIZE` уведомлений
   `push_status='pending'` под `FOR UPDATE SKIP LOCKED`, переход в `sent`/`skipped`
   и подготовка сообщений. Коммит до сети: строки уведомлений не держатся
   заблокированными, пока идёт HTTP к FCM (иначе `POST /notifications/{id}/read`
   ждал бы таймаута FCM). Сбой подготовки одного уведомления помечает его
   `skipped` и не останавливает пачку.
2. `send_deliveries` — HTTP к FCM вне транзакции, `send_each` пачками из целых
   уведомлений. Если FCM недоступен для всей пачки (OAuth-токен не обновился,
   исключение из `send_each`, соединение с FCM не установлено), отправка
   останавливается, а уведомления без единого ответа FCM, моложе 30 мин,
   `release_claims` возвращает в `pending` — их повторит следующий проход.
3. `apply_results` — короткая транзакция по устройствам: удаление мёртвых токенов,
   `failure_count`/`last_error_at`, `last_success_at`; набор пар для повтора с
   бэкоффом. Временные ошибки устройство не удаляют.

Видны только закоммиченные уведомления (P1): Beat читает их своей транзакцией,
откаченная транзакция создателя push не даёт. P2 — «не больше одного раза» с
оговорками. Сбой воркера между захватом и отправкой теряет push, а не дублирует
его. Обратно в `pending` уведомление возвращает только сбой, при котором запрос к
FCM гарантированно не ушёл (соединение не установлено, OAuth до отправки), и
только моложе 30 мин. Дубль возможен в двух случаях, где FCM мог принять
сообщение: SDK сам повторяет POST после таймаута чтения или обрыва
(`Retry(read=1)` в firebase-admin), а Celery-повтор после таймаута шлёт его ещё
раз — не больше `len(RETRY_COUNTDOWNS)` раз. Исключение из `send_each` возможно и
после ухода части пачки: дубль ограничен теми же 30 мин.

Код синхронный (Celery); все timestamps — UTC.
"""

import enum
import json
import traceback
import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import groupby
from typing import Any

from firebase_admin import exceptions as fb_exceptions
from firebase_admin import messaging
from sqlalchemy import delete, exists, func, literal, or_, select, update
from sqlalchemy.orm import Session
from urllib3 import exceptions as urllib3_exceptions

from src.app.core import firebase
from src.app.core.logging import get_logger
from src.app.models.notification import Notification, NotificationPushStatus
from src.app.models.push_device import PushDevice

logger = get_logger(__name__)

# Пачка захвата: столько строк `notifications` держится под `FOR UPDATE` до коммита
# захвата и столько уведомлений уходит за один цикл захват → отправка → ответы.
PUSH_BATCH_SIZE = 64
# P3: старше — `skipped` без отправки; столько же живёт сообщение в FCM (TTL).
PUSH_MAX_AGE = timedelta(hours=6)
PUSH_TTL_SECONDS = int(PUSH_MAX_AGE.total_seconds())
# P5: лимит FCM — 4096 байт. Бюджет на JSON поля `data` меньше: FCM оборачивает
# data в свой JSON для web push (`from`, `priority`, `fcmMessageId`, ~150 байт), а
# шифрование aes128gcm добавляет ~100 байт.
MAX_DATA_BYTES = 3584
# Сообщений на вызов `messaging.send_each` (предел SDK — 500). SDK шлёт их пулом
# потоков, поток на сообщение: предел держит число потоков на вызов и объём,
# который успевает уйти до обнаружения сбоя всей пачки. Устройств у пользователя
# не больше 10, поэтому уведомление целиком помещается в одну пачку. HTTP 500/503
# SDK сам повторяет до 4 раз с паузой (urllib3 `Retry`), до нас доходит уже итог.
FCM_MAX_MESSAGES_PER_CALL = 10
# Устройство, которое не регистрировалось дольше, удаляет плановая очистка
# (`cleanup_stale_push_devices`). Клиенты регистрируются при каждом запуске, живые
# устройства обновляют `last_seen_at`.
PUSH_DEVICE_MAX_IDLE = timedelta(days=60)
# P7: задержки повторов (с) после HTTP-ответа FCM 429/500/503. ≤ 30 мин: воркер
# держит отложенную задачу неподтверждённой до срока, а Redis-брокер переотдаёт
# неподтверждённое по `visibility_timeout` (дефолт kombu — 1 ч, в celery_app не
# переопределён): более долгая задержка дала бы дубль повтора. Сумма ~1,5 ч — в
# пределах TTL; повтор, который вышел бы за 6 ч от создания уведомления, не
# планируется.
RETRY_COUNTDOWNS = (60, 300, 900, 1800, 1800)
# Повтор, которому не досталась блокировка разбора, переносится на столько секунд.
RETRY_BUSY_COUNTDOWN = 15
# Пауза перед новой попыткой уведомления, вернувшегося в `pending` из-за сбоя FCM
# целиком: возраст уведомления на момент сбоя, но от 1 до 5 мин (≈ удвоение от
# попытки к попытке). Без паузы устойчивый сбой гонял бы те же строки каждые 10 с.
RELEASE_COOLDOWN_MIN = timedelta(minutes=1)
RELEASE_COOLDOWN_MAX = timedelta(minutes=5)
# Страховка от дублей: старше — уведомление после сбоя пачки остаётся `sent`
# (push теряется, лог). Ограничивает число возвратов, если сбой пачки всё же
# случился после ухода части сообщений.
RELEASE_MAX_AGE = timedelta(minutes=30)
# Причины, при которых запрос к FCM гарантированно не ушёл: соединение не
# установлено. В urllib3 2.x `NameResolutionError` — подкласс
# `NewConnectionError`, тот — `ConnectTimeoutError`; перечислены для ясности.
_NOT_SENT_ERRORS = (
    urllib3_exceptions.NameResolutionError,
    urllib3_exceptions.NewConnectionError,
    urllib3_exceptions.ConnectTimeoutError,
)

# P6: у этих типов push схлопывается по смене, у остальных — по уведомлению.
_SHIFT_TAG_PREFIXES = ("checklist_", "shift_")
_ELLIPSIS = "…"


@dataclass(frozen=True, slots=True)
class Delivery:
    """Одно сообщение FCM: уведомление → устройство. `user_id` — получатель
    уведомления, перед отправкой устройство должно всё ещё принадлежать ему."""

    notification_id: uuid.UUID
    notification_created_at: datetime
    device_id: uuid.UUID
    user_id: uuid.UUID
    message: Any  # messaging.Message


class Outcome(enum.StrEnum):
    success = "success"
    remove = "remove"  # токен мёртв: удалить устройство
    # HTTP-ответ FCM 429/500/503 или ошибка, после которой FCM мог принять
    # сообщение (таймаут чтения, обрыв, 200 без JSON): failure_count += 1,
    # ограниченный Celery-повтор.
    transient = "transient"
    # Соединение с FCM не установлено (`_NOT_SENT_ERRORS`): запрос гарантированно
    # не ушёл. SDK отдаёт это по каждому сообщению, но это сбой всей пачки —
    # отправка останавливается (`SendReport`), уведомления возвращаются в `pending`.
    network = "network"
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
    error: BaseException | None = None


@dataclass(slots=True)
class SendReport:
    """Итог `send_deliveries`. `unsent` — сообщения, которые не ушли из-за сбоя
    всей пачки (`error`: OAuth, соединение не установлено, исключение из
    `send_each`): сообщения этой пачки без ответа FCM и все следующие пачки."""

    results: list[DeliveryResult] = field(default_factory=list)
    unsent: list[Delivery] = field(default_factory=list)
    error: BaseException | None = None

    def releasable(self) -> set[uuid.UUID]:
        """Уведомления, которые можно вернуть в `pending`: ни одно их сообщение не
        получило ответа FCM. У частично отправленного уведомления неотправленные
        сообщения теряются — возврат продублировал бы ушедшие (P2)."""
        answered = {r.delivery.notification_id for r in self.results}
        return {d.notification_id for d in self.unsent} - answered


@dataclass(slots=True)
class ClaimResult:
    processed: int = 0
    sent: int = 0
    skipped: int = 0
    errors: int = 0
    # Захвачено повторно после сбоя FCM целиком (`push_processed_at` уже был).
    retried: int = 0
    deliveries: list[Delivery] = field(default_factory=list)


@dataclass(slots=True)
class RetryTarget:
    notification_created_at: datetime
    device_ids: list[uuid.UUID] = field(default_factory=list)


@dataclass(slots=True)
class ApplyResult:
    success: int = 0
    removed: int = 0
    transient: int = 0  # временная ошибка или сбой пачки при повторе: будет повтор
    failed: int = 0  # ошибки учётных данных и прочие, без повтора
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
    `token`. Его `DeprecationWarning` приписан этому модулю и фильтром Python по
    умолчанию не выводится; в pytest он отфильтрован в `pyproject.toml`."""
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
            user_id=notification.user_id,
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


def claim_pending(session: Session, *, enabled: bool, now: datetime | None = None) -> ClaimResult:
    """Захватить пачку `pending`-уведомлений и подготовить сообщения. Не коммитит.

    Переходы: push выключен (P4) или уведомление старше 6 ч (P3) → `skipped`; у
    получателя нет устройств → `skipped`; иначе `sent` и по сообщению на каждое
    устройство получателя, обоих приложений (P8). Сбой подготовки одного
    уведомления (чистый Python, без БД) помечает его `skipped` и не останавливает
    пачку; статусы пишутся двумя UPDATE на пачку.

    Уведомление, вернувшееся в `pending` после сбоя FCM целиком (`release_claims`
    поставил `push_processed_at`), берётся снова только после паузы: возраст на
    момент сбоя, от `RELEASE_COOLDOWN_MIN` до `RELEASE_COOLDOWN_MAX`."""
    now = now or datetime.now(UTC)
    cooldown = func.least(
        func.greatest(
            Notification.push_processed_at - Notification.created_at, RELEASE_COOLDOWN_MIN
        ),
        RELEASE_COOLDOWN_MAX,
    )
    notifications = list(
        session.execute(
            select(Notification)
            .where(
                Notification.push_status == NotificationPushStatus.pending,
                or_(
                    Notification.push_processed_at.is_(None),
                    Notification.push_processed_at < literal(now) - cooldown,
                ),
            )
            .order_by(Notification.created_at)
            .limit(PUSH_BATCH_SIZE)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    result = ClaimResult(
        processed=len(notifications),
        retried=sum(n.push_processed_at is not None for n in notifications),
    )
    if not notifications:
        return result

    devices = (
        _devices_by_user(
            session, (n.user_id for n in notifications if not is_stale(n.created_at, now))
        )
        if enabled
        else {}
    )
    sent_ids: list[uuid.UUID] = []
    skipped_ids: list[uuid.UUID] = []
    for notification in notifications:
        recipients = devices.get(notification.user_id)
        if not recipients or is_stale(notification.created_at, now):
            skipped_ids.append(notification.id)
            continue
        try:
            deliveries = _deliveries_for(notification, recipients)
        except Exception as exc:
            result.errors += 1
            logger.error(
                "push_notification_failed",
                notification_id=str(notification.id),
                **error_fields(exc),
            )
            skipped_ids.append(notification.id)
            continue
        sent_ids.append(notification.id)
        result.deliveries.extend(deliveries)

    for status, ids in (
        (NotificationPushStatus.sent, sent_ids),
        (NotificationPushStatus.skipped, skipped_ids),
    ):
        if ids:
            session.execute(
                update(Notification)
                .where(Notification.id.in_(ids))
                .values(push_status=status, push_processed_at=now)
                .execution_options(synchronize_session=False)
            )
    result.sent = len(sent_ids)
    result.skipped = len(skipped_ids)
    return result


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


def _request_not_sent(exc: BaseException) -> bool:
    """Причина ошибки SDK — соединение не установлено (`_NOT_SENT_ERRORS`).

    Цепочка: `FirebaseError.cause` (исключение requests) → `args[0]`
    (`MaxRetryError` urllib3) → `reason` (итог последней попытки). `__context__`
    не смотрится: там бывают ошибки, уже обработанные по пути. Ограничение: если
    первая попытка urllib3 отправила запрос, а повтор не смог соединиться, итог —
    ошибка соединения; такой возврат в `pending` ограничен `RELEASE_MAX_AGE`."""
    stack: list[object] = [exc]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, _NOT_SENT_ERRORS):
            return True
        stack.extend(
            (
                getattr(current, "cause", None),
                current.__cause__,
                getattr(current, "reason", None),
                *current.args,
            )
        )
    return False


def classify(exc: BaseException | None) -> Outcome:
    """Исход отправки по исключению из `SendResponse.exception` (`None` — успех).

    Сеть SDK отдаёт по каждому сообщению, без HTTP-ответа: `requests.Timeout` →
    `DeadlineExceededError`, `ConnectionError` → `UnavailableError` (в том числе
    таймаут чтения и обрыв после исчерпания `Retry` urllib3), прочее, включая 200
    с телом не-JSON, → `UnknownError`. `network` (сбой пачки, возврат в `pending`)
    — только когда соединение не установлено и запрос гарантированно не ушёл.
    Таймаут чтения, обрыв и 200 без JSON — `transient`: FCM мог принять сообщение,
    повтор ограничен `RETRY_COUNTDOWNS`.

    Порядок проверок важен: `SenderIdMismatchError` — подкласс
    `PermissionDeniedError`, `ThirdPartyAuthError` — `UnauthenticatedError`,
    `QuotaExceededError` — `ResourceExhaustedError`."""
    if exc is None:
        return Outcome.success
    if getattr(exc, "http_response", None) is None and _request_not_sent(exc):
        return Outcome.network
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
    """Отправить сообщения пачками `send_each` (`chunk_deliveries`).

    Сбой всей пачки останавливает отправку — следующие пачки упали бы так же:
    - OAuth-токен не обновился (`firebase.ensure_access_token` перед пачкой: иначе
      токен обновлял бы каждый поток `send_each`, и сбой одного из них уронил бы
      пачку, часть которой уже ушла);
    - исключение из `send_each`;
    - соединение с FCM не установлено (`Outcome.network`) хотя бы у одного
      сообщения пачки.
    Логирует вызывающий — один раз за проход."""
    report = SendReport()
    chunks = chunk_deliveries(deliveries)
    for index, chunk in enumerate(chunks):
        rest = [d for later in chunks[index + 1 :] for d in later]
        try:
            firebase.ensure_access_token()
            batch = firebase.send_each([d.message for d in chunk])
            responses = list(batch.responses)
            if len(responses) != len(chunk):
                msg = "FCM batch response size mismatch"
                raise RuntimeError(msg)
        except Exception as exc:
            report.error = exc
            report.unsent = chunk + rest
            return report
        results = []
        for delivery, response in zip(chunk, responses, strict=True):
            error = None
            if not response.success:
                error = response.exception or RuntimeError("FCM response without message id")
            results.append(DeliveryResult(delivery, classify(error), error))
        network = [r for r in results if r.outcome is Outcome.network]
        report.results.extend(r for r in results if r.outcome is not Outcome.network)
        if network:
            report.error = network[0].error
            report.unsent = [r.delivery for r in network] + rest
            return report
    return report


def drop_moved_devices(session: Session, deliveries: Sequence[Delivery]) -> list[Delivery]:
    """Отбросить сообщения на устройства, которые после захвата удалены или перешли
    к другому пользователю (вход под другим аккаунтом в том же браузере): чужое
    уведомление туда не шлём. Один SELECT на пачку."""
    if not deliveries:
        return []
    # `.all()`: у `Result` есть `keys()`, и `dict(result)` принял бы его за mapping.
    rows = session.execute(
        select(PushDevice.id, PushDevice.user_id).where(
            PushDevice.id.in_({d.device_id for d in deliveries})
        )
    ).tuples()
    owners = dict(rows.all())
    return [d for d in deliveries if owners.get(d.device_id) == d.user_id]


def has_release_backlog(session: Session) -> bool:
    """Есть уведомления, вернувшиеся в `pending` после сбоя FCM целиком: идёт серия
    сбоев (для уровня лога — `error` только в её начале)."""
    return bool(
        session.execute(
            select(
                exists().where(
                    Notification.push_status == NotificationPushStatus.pending,
                    Notification.push_processed_at.is_not(None),
                )
            )
        ).scalar()
    )


def release_claims(
    session: Session, notification_ids: Iterable[uuid.UUID], *, now: datetime | None = None
) -> int:
    """Вернуть в `pending` уведомления, push которых не ушёл из-за сбоя FCM целиком:
    захват пометил их `sent` до сети. `push_processed_at = now` — отметка сбоя:
    `claim_pending` возьмёт их снова после паузы, а старше 6 ч пометит `skipped`
    (P3). Уведомления старше `RELEASE_MAX_AGE` остаются `sent` (push теряется,
    один `warning`): страховка от дублей. Не коммитит."""
    now = now or datetime.now(UTC)
    ids = set(notification_ids)
    if not ids:
        return 0
    released = set(
        session.execute(
            update(Notification)
            .where(
                Notification.id.in_(ids),
                Notification.push_status == NotificationPushStatus.sent,
                Notification.created_at >= now - RELEASE_MAX_AGE,
            )
            .values(push_status=NotificationPushStatus.pending, push_processed_at=now)
            .returning(Notification.id)
            .execution_options(synchronize_session=False)
        ).scalars()
    )
    if kept := ids - released:
        logger.warning(
            "push_release_too_old",
            notifications=len(kept),
            max_age_minutes=int(RELEASE_MAX_AGE.total_seconds() // 60),
        )
    return len(released)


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

    auth_errors: list[DeliveryResult] = []
    failures: list[DeliveryResult] = []
    for item in results:
        delivery = item.delivery
        match item.outcome:
            case Outcome.success:
                applied.success += 1
            case Outcome.transient | Outcome.batch_failed:
                applied.transient += 1
                if delivery.device_id not in remove:
                    applied.retries.setdefault(
                        delivery.notification_id,
                        RetryTarget(delivery.notification_created_at),
                    ).device_ids.append(delivery.device_id)
            case Outcome.auth_error:
                auth_errors.append(item)
            case Outcome.failed:
                failures.append(item)
    applied.failed = len(auth_errors) + len(failures)

    for event, items, log in (
        ("push_auth_failed", auth_errors, logger.error),
        ("push_send_failed", failures, logger.warning),
    ):
        if items:
            first = items[0].error
            log(event, messages=len(items), **(error_fields(first) if first else {}))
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
