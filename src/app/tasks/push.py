"""Celery-задачи push через FCM (`web_push`).

- `dispatch_push_notifications` — Beat каждые 10 с: разбирает `pending`-
  уведомления пачками (`services/push.py`: захват → отправка → ответы FCM).
  Интервал 10 с даёт задержку от коммита уведомления до отправки в пределах
  ~10–20 с (цель ТЗ — не больше минуты) без связи с кодом создания уведомлений:
  async-эндпоинты и sync Beat-задачи ничего не вызывают и не замедляются.
  Одновременно идёт не больше одного разбора (advisory-блокировка): тик с
  медленным FCM не копит параллельные задачи, которые заняли бы все слоты
  воркера и задержали бы остальные Beat-задачи.
  Если FCM недоступен для всей пачки (OAuth, сеть, исключение из `send_each`),
  проход останавливается, неотправленные уведомления возвращаются в `pending` с
  отметкой времени и уходят после паузы 1–5 мин (старше 6 ч — `skipped`). Лог —
  `error` в начале серии сбоев, дальше `warning`, при восстановлении `info`.
- `retry_push_delivery` — повтор после HTTP-ответа FCM 429/500/503, планируется с
  задержкой из `RETRY_COUNTDOWNS`; выполняется под той же блокировкой, что и разбор,
  поэтому push занимает не больше одного слота воркера.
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
    ClaimResult,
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

    def add_claimed(self, claimed: ClaimResult) -> None:
        self.processed += claimed.processed
        self.sent += claimed.sent
        self.skipped += claimed.skipped
        self.errors += claimed.errors
        self.messages += len(claimed.deliveries)

    def add_applied(self, applied: ApplyResult) -> None:
        self.success += applied.success
        self.removed += applied.removed
        self.transient += applied.transient
        self.failed += applied.failed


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


def _deliver(
    deliveries: Sequence[Delivery], attempt: int, *, claimed_retried: int = 0
) -> tuple[ApplyResult, SendReport]:
    """Отправить, применить ответы FCM и запланировать повтор номер `attempt + 1`.

    Перед отправкой отбрасываются устройства, которые после захвата перешли к
    другому пользователю или удалены. Сбой всей пачки (`SendReport.error`):
    - в проходе Beat (`attempt == 0`) уведомления, ни одно сообщение которых не
      получило ответа FCM, возвращаются в `pending`; лог — `error` в начале серии
      сбоев, `warning` дальше (`claimed_retried` — сколько уведомлений прохода уже
      возвращались, плюс `has_release_backlog`);
    - в повторе — планируется следующий повтор этих сообщений, лог `warning`.
    Устройства в обоих случаях не трогаются."""
    with get_sync_session() as session:
        deliveries = push_service.drop_moved_devices(session, deliveries)
    report = push_service.send_deliveries(deliveries)
    results = list(report.results)
    released = 0
    series_ongoing = recovered = False
    now = datetime.now(UTC)
    with get_sync_session() as session:
        if attempt == 0:
            if report.error is not None:
                series_ongoing = claimed_retried > 0 or push_service.has_release_backlog(session)
                released = push_service.release_claims(session, report.releasable(), now=now)
            elif claimed_retried:
                recovered = not push_service.has_release_backlog(session)
        else:
            results += [
                DeliveryResult(d, Outcome.batch_failed, report.error) for d in report.unsent
            ]
        applied = push_service.apply_results(session, results, now=now)
    _schedule_retries(applied.retries, attempt + 1, now)
    if report.error is not None:
        first_failure = attempt == 0 and not series_ongoing
        (logger.error if first_failure else logger.warning)(
            "push_send_batch_failed",
            attempt=attempt,
            series_start=first_failure,
            unsent=len(report.unsent),
            released=released,
            **push_service.error_fields(report.error),
        )
    elif recovered:
        logger.info("push_send_recovered", retried=claimed_retried)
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
        deadline = target.notification_created_at + push_service.PUSH_MAX_AGE
        try:
            retry_push_delivery.apply_async(
                args=[
                    str(notification_id),
                    [str(d) for d in target.device_ids],
                    attempt,
                    deadline.isoformat(),
                ],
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
            claimed = push_service.claim_pending(session, enabled=enabled)
        totals.add_claimed(claimed)
        if claimed.deliveries:
            # Уведомления пачки уже помечены `sent` и закоммичены: сбой записи
            # ответов теряет только их push и не останавливает разбор следующих.
            try:
                applied, report = _deliver(
                    claimed.deliveries, attempt=0, claimed_retried=claimed.retried
                )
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
def retry_push_delivery(
    notification_id: str, device_ids: list[str], attempt: int, deadline: str
) -> None:
    """Повтор номер `attempt` отправки уведомления на устройства с временной ошибкой.

    `deadline` (ISO-8601) — `created_at` уведомления + 6 ч: позже повтор не нужен и
    не переносится. Под той же блокировкой, что и разбор: занят — тот же повтор
    переносится на `RETRY_BUSY_COUNTDOWN` с, попытка не тратится."""
    if datetime.now(UTC) >= datetime.fromisoformat(deadline):
        logger.info("push_retry_expired", notification_id=notification_id, attempt=attempt)
        return
    if not firebase.push_enabled():
        return
    with _single_dispatcher() as acquired:
        if not acquired:
            logger.info(
                "push_retry_deferred",
                notification_id=notification_id,
                attempt=attempt,
                countdown=push_service.RETRY_BUSY_COUNTDOWN,
            )
            retry_push_delivery.apply_async(
                args=[notification_id, device_ids, attempt, deadline],
                countdown=push_service.RETRY_BUSY_COUNTDOWN,
            )
            return
        _retry(notification_id, device_ids, attempt)


def _retry(notification_id: str, device_ids: list[str], attempt: int) -> None:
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
        failed=applied.failed,
    )


@celery_app.task(name="cleanup_stale_push_devices", ignore_result=True)
def cleanup_stale_push_devices() -> None:
    """Удалить устройства без регистрации дольше `PUSH_DEVICE_MAX_IDLE` (60 дней).
    Работает и при выключенном push."""
    with get_sync_session() as session:
        removed = push_service.delete_stale_devices(session)
    logger.info("push_devices_cleaned", removed=removed)
