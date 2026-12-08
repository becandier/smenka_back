"""Celery-задачи push через FCM (`web_push`).

- `dispatch_push_notifications` — Beat каждые 10 с: разбирает `pending`-
  уведомления пачками (`services/push.py`: захват → отправка → ответы FCM).
  Интервал 10 с даёт задержку от коммита уведомления до отправки в пределах
  ~10–20 с (цель ТЗ — не больше минуты) без связи с кодом создания уведомлений:
  async-эндпоинты и sync Beat-задачи ничего не вызывают и не замедляются.
- `retry_push_delivery` — повтор для устройств с временной ошибкой FCM,
  планируется с задержкой из `RETRY_COUNTDOWNS`.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from src.app.core import firebase
from src.app.core.celery_app import celery_app
from src.app.core.database import get_sync_session
from src.app.core.logging import get_logger
from src.app.services import push as push_service
from src.app.services.push import ApplyResult, Delivery, RetryTarget

logger = get_logger(__name__)

# Предохранитель за один запуск: 50 × 64 = 3200 уведомлений — очередь после
# простоя разбирается за несколько тиков, остаток доберёт следующий тик.
DISPATCH_MAX_BATCHES = 50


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


def _deliver(deliveries: Sequence[Delivery], attempt: int) -> ApplyResult:
    """Отправить, применить ответы FCM и запланировать повтор номер `attempt + 1`."""
    results = push_service.send_deliveries(deliveries)
    now = datetime.now(UTC)
    with get_sync_session() as session:
        applied = push_service.apply_results(session, results, now=now)
    _schedule_retries(applied.retries, attempt + 1, now)
    return applied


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
            # Уведомления пачки уже помечены `sent` и закоммичены: сбой отправки
            # или записи ответов теряет только их push и не останавливает разбор
            # следующих пачек.
            try:
                totals.add_applied(_deliver(claimed.deliveries, attempt=0))
            except Exception as exc:
                totals.errors += 1
                logger.error(
                    "push_deliver_failed",
                    messages=len(claimed.deliveries),
                    **push_service.error_fields(exc),
                )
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


@celery_app.task(name="retry_push_delivery", ignore_result=True)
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
    applied = _deliver(deliveries, attempt)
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
