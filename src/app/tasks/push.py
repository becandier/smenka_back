"""Celery-задачи push через FCM (`web_push`).

- `dispatch_push_notifications` — Beat каждые 10 с: разбирает `pending`-
  уведомления пачками (`services/push.py`: захват → отправка → ответы FCM).
  Интервал 10 с даёт задержку от коммита уведомления до отправки в пределах
  ~10–20 с (цель ТЗ — не больше минуты) без связи с кодом создания уведомлений:
  async-эндпоинты и sync Beat-задачи ничего не вызывают и не замедляются.
  Одновременно идёт не больше одного разбора (advisory-блокировка): тик с
  медленным FCM не копит параллельные задачи, которые заняли бы все слоты
  воркера и задержали бы остальные Beat-задачи.
  Если `send_each` упал целиком (OAuth, сеть, учётные данные), проход
  останавливается, неотправленные уведомления возвращаются в `pending` и уходят
  следующим проходом (старше 6 ч — `skipped`); ошибка — один `error` за проход.
- `retry_push_delivery` — повтор для устройств с временной ошибкой FCM,
  планируется с задержкой из `RETRY_COUNTDOWNS`.
- `cleanup_stale_push_devices` — раз в сутки удаляет устройства, которые не
  регистрировались 60 дней.
"""

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select

from src.app.core import firebase
from src.app.core.celery_app import celery_app
from src.app.core.database import get_sync_session
from src.app.core.logging import get_logger
from src.app.services import push as push_service
from src.app.services.push import (
    ApplyResult,
    Delivery,
    DeliveryResult,
    Outcome,
    RetryTarget,
    SendReport,
)

logger = get_logger(__name__)

# Предохранитель за один запуск: 50 × 64 = 3200 уведомлений — очередь после
# простоя разбирается за несколько тиков, остаток доберёт следующий тик.
DISPATCH_MAX_BATCHES = 50
DISPATCH_LOCK_NAME = "dispatch_push_notifications"


@dataclass(slots=True)
class _Totals:
    processed: int = 0
    sent: int = 0
    skipped: int = 0
    errors: int = 0
    messages: int = 0
    success: int = 0
    removed: int = 0
    transient: int = 0
    failed: int = 0

    def add_applied(self, applied: ApplyResult) -> None:
        self.success += applied.success
        self.removed += applied.removed
        self.transient += applied.transient
        self.failed += applied.failed + applied.auth_errors


@contextmanager
def _single_dispatcher() -> Iterator[bool]:
    """`True`, если этот разбор единственный. Блокировка уровня транзакции
    держится на отдельном соединении до конца разбора и снимается при commit,
    rollback или обрыве соединения — зависнуть после падения воркера не может.
    Транзакция только с блокировкой не держит снимок и не мешает VACUUM."""
    with get_sync_session() as session:
        acquired = session.execute(
            select(func.pg_try_advisory_xact_lock(func.hashtextextended(DISPATCH_LOCK_NAME, 0)))
        ).scalar_one()
        yield bool(acquired)


def _deliver(deliveries: Sequence[Delivery], attempt: int) -> tuple[ApplyResult, SendReport]:
    """Отправить, применить ответы FCM и запланировать повтор номер `attempt + 1`.

    Сбой `send_each` целиком: в проходе Beat (`attempt == 0`) неотправленные
    уведомления возвращаются в `pending`; в повторе — планируется следующий повтор
    этих сообщений. Устройства в обоих случаях не трогаются. Ошибка — один `error`."""
    report = push_service.send_deliveries(deliveries)
    results = list(report.results)
    released = 0
    now = datetime.now(UTC)
    with get_sync_session() as session:
        if attempt == 0:
            released = push_service.release_claims(
                session, {d.notification_id for d in report.unsent}
            )
        else:
            results += [DeliveryResult(d, Outcome.batch_failed) for d in report.unsent]
        applied = push_service.apply_results(session, results, now=now)
    _schedule_retries(applied.retries, attempt + 1, now)
    if report.error is not None:
        logger.error(
            "push_send_batch_failed",
            attempt=attempt,
            unsent=len(report.unsent),
            released=released,
            **push_service.error_fields(report.error),
        )
    return applied, report


def _schedule_retries(retries: dict[uuid.UUID, RetryTarget], attempt: int, now: datetime) -> None:
    for notification_id, target in retries.items():
        countdown = push_service.retry_countdown(attempt, target.notification_created_at, now)
        if countdown is None:
            logger.info(
                "push_retry_exhausted",
                notification_id=str(notification_id),
                devices=len(target.device_ids),
                attempt=attempt,
            )
            continue
        try:
            retry_push_delivery.apply_async(
                args=[str(notification_id), [str(d) for d in target.device_ids], attempt],
                countdown=countdown,
            )
        except Exception as exc:
            logger.error(
                "push_retry_schedule_failed",
                notification_id=str(notification_id),
                **push_service.error_fields(exc),
            )


@celery_app.task(name="dispatch_push_notifications", ignore_result=True)
def dispatch_push_notifications() -> None:
    with _single_dispatcher() as acquired:
        if not acquired:
            logger.info("push_dispatch_already_running")
            return
        _dispatch()


def _dispatch() -> None:
    enabled = firebase.push_enabled()
    totals = _Totals()
    for _ in range(DISPATCH_MAX_BATCHES):
        with get_sync_session() as session:
            claimed = push_service.claim_pending(
                session, enabled=enabled, limit=push_service.PUSH_BATCH_SIZE
            )
        totals.processed += claimed.processed
        totals.sent += claimed.sent
        totals.skipped += claimed.skipped
        totals.errors += claimed.errors
        totals.messages += len(claimed.deliveries)
        if claimed.deliveries:
            # Уведомления пачки уже помечены `sent` и закоммичены: сбой записи
            # ответов теряет только их push и не останавливает разбор следующих.
            try:
                applied, report = _deliver(claimed.deliveries, attempt=0)
            except Exception as exc:
                totals.errors += 1
                logger.error(
                    "push_deliver_failed",
                    messages=len(claimed.deliveries),
                    **push_service.error_fields(exc),
                )
            else:
                totals.add_applied(applied)
                if report.error is not None:
                    # FCM недоступен для всех: следующие пачки упали бы так же.
                    totals.errors += 1
                    break
        if claimed.processed < push_service.PUSH_BATCH_SIZE:
            break
    if totals.processed:
        logger.info(
            "push_notifications_dispatched",
            enabled=enabled,
            processed=totals.processed,
            sent=totals.sent,
            skipped=totals.skipped,
            errors=totals.errors,
            messages=totals.messages,
            success=totals.success,
            removed=totals.removed,
            transient=totals.transient,
            failed=totals.failed,
        )


# `acks_late=False` (глобально в celery_app — `True`): упавший после отправки
# воркер не должен получить задачу повторно и отправить push второй раз (P2).
# Подтверждение приходит при старте выполнения, отложенная до `countdown` задача
# до этого момента не подтверждена и рестарт воркера не теряет её.
@celery_app.task(name="retry_push_delivery", ignore_result=True, acks_late=False)
def retry_push_delivery(notification_id: str, device_ids: list[str], attempt: int) -> None:
    """Повтор номер `attempt` отправки уведомления на устройства с временной ошибкой."""
    if not firebase.push_enabled():
        return
    with get_sync_session() as session:
        deliveries = push_service.load_retry(
            session, uuid.UUID(notification_id), [uuid.UUID(d) for d in device_ids]
        )
    if not deliveries:
        return
    applied, _ = _deliver(deliveries, attempt)
    logger.info(
        "push_retry_done",
        notification_id=notification_id,
        attempt=attempt,
        messages=len(deliveries),
        success=applied.success,
        removed=applied.removed,
        transient=applied.transient,
        failed=applied.failed + applied.auth_errors,
    )


@celery_app.task(name="cleanup_stale_push_devices", ignore_result=True)
def cleanup_stale_push_devices() -> None:
    """Удалить устройства без регистрации дольше `PUSH_DEVICE_MAX_IDLE` (60 дней).
    Работает и при выключенном push."""
    with get_sync_session() as session:
        removed = push_service.delete_stale_devices(session)
    logger.info("push_devices_cleaned", removed=removed)
