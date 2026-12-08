"""Celery Beat задача уведомлений по чек-листам (`checklist_notifications`, R2).

Раз в 60 секунд отрабатывает наступившие `pending`-задания
(`checklist_notification_jobs.due_at <= now`) пачками по
`DISPATCH_BATCH_SIZE`; каждая пачка — своя транзакция (уведомления и смена
статуса задания коммитятся вместе), каждое задание внутри — свой SAVEPOINT
(упавшее помечается `skipped/error`, остальные отрабатываются). Логика —
`services/checklist_notification.dispatch_due_jobs`; задача только режет работу
на пачки и логирует итог.
Задания, просроченные из-за простоя воркера, отправляются при следующем
прогоне, если условия отправки всё ещё выполнены.
"""

from src.app.core.celery_app import celery_app
from src.app.core.database import get_sync_session
from src.app.core.logging import get_logger
from src.app.services.checklist_notification import (
    DISPATCH_BATCH_SIZE,
    DispatchStats,
    dispatch_due_jobs,
)

logger = get_logger(__name__)

# Предохранитель от бесконечного цикла за один запуск: 50 × 64 = 3200 заданий
# за тик (~190 тыс. в час) — на порядки выше ожидаемого потока, так что очередь,
# накопившаяся за часы простоя, разбирается за несколько тиков. Остаток доберёт
# следующий тик через минуту.
DISPATCH_MAX_BATCHES = 50


@celery_app.task(name="dispatch_checklist_notifications")
def dispatch_checklist_notifications() -> None:
    totals = DispatchStats()
    for _ in range(DISPATCH_MAX_BATCHES):
        with get_sync_session() as session:
            stats = dispatch_due_jobs(session, limit=DISPATCH_BATCH_SIZE)
        totals.add(stats)
        if stats.processed < DISPATCH_BATCH_SIZE:
            break
    if totals.processed:
        logger.info(
            "checklist_notifications_dispatched",
            processed=totals.processed,
            sent=totals.sent,
            skipped=totals.skipped,
            notifications=totals.notifications,
            errors=totals.errors,
        )
