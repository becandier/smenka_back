from celery import Celery  # type: ignore[import-untyped]
from celery.schedules import crontab  # type: ignore[import-untyped]
from celery.signals import task_failure, worker_init  # type: ignore[import-untyped]

from src.app.core.config import get_settings
from src.app.core.firebase import log_push_status
from src.app.core.logging import get_logger
from src.app.core.sentry import init_sentry

settings = get_settings()
logger = get_logger(__name__)

# Worker тоже инициализирует Sentry: при включённом DSN падения задач
# автоматически уходят в Sentry через CeleryIntegration. При пустом DSN — no-op.
init_sentry()

celery_app = Celery(
    "smenka",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    # Мониторинг (видимость во Flower/мониторинге, поднимается в проде — devops.md).
    task_track_started=True,
    task_send_sent_event=True,
    worker_send_task_events=True,
    # Транзиентная устойчивость: задача переотдаётся при падении воркера,
    # авто-завершение смен критично и не должно молча теряться.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    include=[
        "src.app.tasks.shifts",
        "src.app.tasks.cleanup",
        "src.app.tasks.subscriptions",
        "src.app.tasks.checklist_notifications",
        "src.app.tasks.push",
    ],
    beat_schedule={
        "auto-finish-stale-shifts": {
            "task": "auto_finish_stale_shifts",
            # 60с (не 300) — авто-завершение по плановому концу графика (work_schedules,
            # R4): задержка закрытия смены до минуты вместо пяти; запрос лёгкий
            # (частичный индекс по scheduled_end_at, только active/paused).
            "schedule": 60.0,
        },
        "auto-finish-stale-pauses": {
            "task": "auto_finish_stale_pauses",
            "schedule": 300.0,
        },
        "finalize-expired-checklist-grace-periods": {
            "task": "finalize_expired_checklist_grace_periods",
            # 60с, как auto-finish-stale-shifts (checklist_grace_period): терминальная
            # фиксация обязательных чек-листов по истечении окна дозаполнения без
            # заметной задержки для отчётов.
            "schedule": 60.0,
        },
        "dispatch-checklist-notifications": {
            "task": "dispatch_checklist_notifications",
            # 60с (checklist_notifications, R2): точность напоминаний — минута;
            # выборка по частичному индексу `(due_at) WHERE status = 'pending'`.
            "schedule": 60.0,
        },
        "dispatch-push-notifications": {
            "task": "dispatch_push_notifications",
            # 10с (web_push, P1): от коммита уведомления до отправки push — в
            # пределах ~20 с; выборка по частичному индексу
            # `(created_at) WHERE push_status = 'pending'`. `expires`: если воркер
            # занят, накопившиеся тики не выполняются пачкой подряд — один свежий
            # тик всё равно разберёт всю очередь.
            "schedule": 10.0,
            "options": {"expires": 30},
        },
        "cleanup-expired-tokens": {
            "task": "cleanup_expired_tokens",
            "schedule": crontab(hour=3, minute=0),
        },
        "cleanup-orphan-files": {
            "task": "cleanup_orphan_files",
            "schedule": crontab(minute=0),  # ежечасно
        },
        "purge-expired-files": {
            "task": "purge_expired_files",
            # storage_housekeeping (заменяет purge_expired_checklist_photos):
            # раз в сутки — объём небольшой (единицы МБ/сутки), ежечасно
            # избыточно; retention_days=0 на любом из трёх правил — no-op.
            "schedule": crontab(hour=2, minute=0),
        },
        "reconcile-storage-objects": {
            "task": "reconcile_storage_objects",
            # storage_housekeeping: сверка "объекты S3 без строки в files" —
            # раз в неделю (не ежедневно: расхождения появляются редко, только
            # при сбое коммита после put_object/delete_file, ищем по всем
            # префиксам категорий). STORAGE_RECONCILE_ENABLED=false — no-op.
            "schedule": crontab(hour=4, minute=0, day_of_week="sunday"),
        },
        "cleanup-stale-push-devices": {
            "task": "cleanup_stale_push_devices",
            # web_push: устройства без регистрации 60 дней (клиенты регистрируются
            # при каждом запуске).
            "schedule": crontab(hour=3, minute=30),
        },
        "notify-subscription-status": {
            "task": "notify_subscription_status",
            # Раз в сутки (tariffs, backend.md «Уведомления»).
            "schedule": crontab(hour=8, minute=0),
        },
    },
)


def _on_task_failure(
    sender: object = None,
    task_id: object = None,
    exception: BaseException | None = None,
    **kwargs: object,
) -> None:
    """Падение задачи → структурированный лог (отправку в Sentry делает
    CeleryIntegration, если DSN задан)."""
    logger.error(
        "celery_task_failed",
        task=getattr(sender, "name", None),
        task_id=task_id,
        error=repr(exception),
    )


task_failure.connect(_on_task_failure)


def _on_worker_init(**kwargs: object) -> None:
    """Старт воркера: один раз предупредить, если push выключен (web_push, P4).
    Только проверка учётных данных — приложение Firebase создаётся лениво в
    дочерних процессах, не до fork."""
    log_push_status("worker")


worker_init.connect(_on_worker_init)
