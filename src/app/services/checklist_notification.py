"""Уведомления по чек-листам (`checklist_notifications`).

- R1 — `schedule_jobs_for_instances`: на старте организационной смены для каждого
  `pending`-экземпляра, у шаблона которого есть правила, создаются задания-снимки
  (`checklist_notification_jobs`) со сроком `due_at` (`compute_due_at`).
- R2 — `dispatch_due_jobs`: отработка наступивших заданий пачкой под
  `FOR UPDATE SKIP LOCKED` (Celery Beat `dispatch_checklist_notifications`),
  каждое задание — в своём SAVEPOINT (сбой одного не останавливает остальные).
- R3 — `notify_shift_checklists_incomplete`: одно уведомление на смену каждому
  руководителю, когда обязательные экземпляры терминально перешли в `incomplete`.
- R4 — `manager_user_ids`: owner + участники `admin` + `employee` с профилем,
  где раздел `checklist_instances` не ниже `view` (та же логика прав, что
  `services/common.has_permission`), без пользователя смены.

R2–R4 написаны один раз на синхронной `Session`: Beat-задачи работают в
sync-сессии, а async-путь финализации (`finalize_shift_checklists`) вызывает
те же функции через `AsyncSession.run_sync` — в той же транзакции и с той же
identity map, без второй реализации выбора получателей и текстов.
"""

import traceback
import uuid
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, joinedload

from src.app.core.access_catalog import LEVEL_VIEW, level_covers
from src.app.core.logging import get_logger
from src.app.models.checklist import ChecklistInstance, ChecklistInstanceStatus
from src.app.models.checklist_notification import (
    ChecklistNotificationAnchor,
    ChecklistNotificationJob,
    ChecklistNotificationJobStatus,
    ChecklistNotificationRecipient,
    ChecklistNotificationSkipReason,
)
from src.app.models.notification import Notification, NotificationType
from src.app.models.organization import MemberRole, Organization, OrganizationMember
from src.app.models.organization_settings import OrganizationSettings
from src.app.models.shift import Shift, ShiftStatus
from src.app.models.subscription import Subscription
from src.app.models.user import User
from src.app.models.work_location import WorkLocation
from src.app.services.checklist_template import get_notification_rules_for_templates
from src.app.services.common import profile_permissions
from src.app.services.entitlements import READ_ONLY_STATUSES, compute_effective_status
from src.app.services.notification_preference import filter_allowed_user_ids_sync

logger = get_logger(__name__)

# Раздел каталога доступа, право на который делает сотрудника «руководителем» (R4).
MANAGERS_SECTION = "checklist_instances"
# Пачка рассылки: каждое задание — свой SAVEPOINT, а больше 64 подтранзакций в
# одной транзакции переполняют кэш subxid в снапшотах PostgreSQL (suboverflow —
# деградация чтения у всех сессий). Пропускная способность — за счёт числа пачек
# за тик (`tasks/checklist_notifications.DISPATCH_MAX_BATCHES`).
DISPATCH_BATCH_SIZE = 64
_TITLE_MAX_LENGTH = 255  # notifications.title VARCHAR(255)


# --- R1. Планирование ---------------------------------------------------------


def compute_due_at(
    anchor: ChecklistNotificationAnchor,
    offset_minutes: int,
    *,
    started_at: datetime,
    scheduled_start_at: datetime | None,
    scheduled_end_at: datetime | None,
) -> datetime | None:
    """Срок отправки задания или `None`, если задание не создаётся.

    `after_start`: база — `max(scheduled_start_at, started_at)` для смены по
    графику (при опоздании сотрудник получает ровно `offset` с фактического
    старта, при раннем старте отсчёт идёт от плана), иначе `started_at`.
    `before_end`: только по графику, `scheduled_end_at − offset`; срок не позже
    старта смены (`<= started_at`) — задание бессмысленно и не создаётся.
    """
    offset = timedelta(minutes=offset_minutes)
    if anchor == ChecklistNotificationAnchor.after_start:
        base = started_at if scheduled_start_at is None else max(scheduled_start_at, started_at)
        return base + offset
    if scheduled_end_at is None:
        return None
    due_at = scheduled_end_at - offset
    if due_at <= started_at:
        return None
    return due_at


async def schedule_jobs_for_instances(
    session: AsyncSession,
    shift: Shift,
    instances: Sequence[ChecklistInstance],
) -> int:
    """Создать задания по правилам шаблонов для только что созданных экземпляров
    смены. Персональная смена, экземпляр сразу `completed` (нет обязательных
    пунктов) и экземпляр без шаблона — без заданий. Правила снимаются на момент
    старта: их последующие изменения на созданные задания не влияют."""
    if shift.organization_id is None:
        return 0
    pending = [
        (instance, instance.template_id)
        for instance in instances
        if instance.status == ChecklistInstanceStatus.pending and instance.template_id is not None
    ]
    if not pending:
        return 0

    rules_by_template = await get_notification_rules_for_templates(
        session, {template_id for _, template_id in pending}
    )
    jobs: list[ChecklistNotificationJob] = []
    for instance, template_id in pending:
        for rule in rules_by_template.get(template_id, []):
            due_at = compute_due_at(
                rule.anchor,
                rule.offset_minutes,
                started_at=shift.started_at,
                scheduled_start_at=shift.scheduled_start_at,
                scheduled_end_at=shift.scheduled_end_at,
            )
            if due_at is None:
                continue
            jobs.append(
                ChecklistNotificationJob(
                    organization_id=shift.organization_id,
                    checklist_instance_id=instance.id,
                    rule_id=rule.id,
                    recipient=rule.recipient,
                    anchor=rule.anchor,
                    offset_minutes=rule.offset_minutes,
                    due_at=due_at,
                    status=ChecklistNotificationJobStatus.pending,
                )
            )
    if not jobs:
        return 0
    session.add_all(jobs)
    await session.flush()
    logger.info("checklist_notification_jobs_scheduled", shift_id=str(shift.id), count=len(jobs))
    return len(jobs)


# --- R4. Руководители и контекст смены ----------------------------------------


def manager_user_ids(
    session: Session,
    org: Organization,
    *,
    exclude_user_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """Уникальные получатели «руководителям» (R4), без `exclude_user_id`
    (пользователя смены — даже если он сам руководитель). Права профиля — как в
    `effective_from_member`: удалённый профиль прав не даёт."""
    members = (
        session.execute(
            select(OrganizationMember)
            .options(joinedload(OrganizationMember.access_profile))
            .where(
                OrganizationMember.organization_id == org.id,
                or_(
                    OrganizationMember.role == MemberRole.admin,
                    OrganizationMember.access_profile_id.isnot(None),
                ),
            )
        )
        .scalars()
        .all()
    )
    user_ids = {org.owner_id}
    for member in members:
        if member.role == MemberRole.admin or level_covers(
            profile_permissions(member).get(MANAGERS_SECTION), LEVEL_VIEW
        ):
            user_ids.add(member.user_id)
    if exclude_user_id is not None:
        user_ids.discard(exclude_user_id)
    return sorted(user_ids, key=str)


def _org_timezone(org: Organization) -> tzinfo:
    try:
        return ZoneInfo(org.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def format_moment(moment: datetime, tz: tzinfo, now: datetime) -> str:
    """`HH:MM` в зоне организации; если дата момента по местному времени — не
    сегодняшняя (относительно `now`), перед временем ставится `DD.MM`."""
    local = moment.astimezone(tz)
    hhmm = local.strftime("%H:%M")
    if local.date() != now.astimezone(tz).date():
        return f"{local.strftime('%d.%m')} {hhmm}"
    return hhmm


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass(frozen=True, slots=True)
class _ShiftContext:
    """Всё, что нужно для текста и payload уведомления по смене."""

    shift: Shift
    org: Organization
    tz: tzinfo
    employee_name: str
    employee_member_id: uuid.UUID | None
    location_name: str | None

    def start_text(self, now: datetime) -> str:
        return format_moment(self.shift.started_at, self.tz, now)

    def payload(self, instances: Sequence[tuple[uuid.UUID, uuid.UUID | None]]) -> dict[str, Any]:
        return {
            "organization_id": str(self.org.id),
            "shift_id": str(self.shift.id),
            "checklist_instance_ids": [str(instance_id) for instance_id, _ in instances],
            "template_ids": [
                str(template_id) for _, template_id in instances if template_id is not None
            ],
            "employee_user_id": str(self.shift.user_id),
            "employee_member_id": (
                str(self.employee_member_id) if self.employee_member_id is not None else None
            ),
        }


class _Lookup:
    """Пакетная загрузка контекста для набора смен (организации, подписки,
    имена, точки) и кэш руководителей по организации — чтобы пачка из сотен
    заданий не превращалась в сотни запросов на каждое."""

    def __init__(self, session: Session, shifts: Iterable[Shift], now: datetime) -> None:
        self._session = session
        self._now = now
        shift_list = [s for s in shifts if s.organization_id is not None]
        org_ids = {s.organization_id for s in shift_list if s.organization_id is not None}
        user_ids = {s.user_id for s in shift_list}
        location_ids = {s.work_location_id for s in shift_list if s.work_location_id is not None}

        self.orgs: dict[uuid.UUID, Organization] = {}
        self._subscriptions: dict[uuid.UUID, Subscription] = {}
        self._members: dict[tuple[uuid.UUID, uuid.UUID], tuple[uuid.UUID, str | None]] = {}
        self._user_names: dict[uuid.UUID, str] = {}
        self._location_names: dict[uuid.UUID, str] = {}
        self._managers: dict[uuid.UUID, list[uuid.UUID]] = {}
        if not org_ids:
            return

        for org in session.execute(
            select(Organization).where(Organization.id.in_(org_ids))
        ).scalars():
            self.orgs[org.id] = org
        for sub in session.execute(
            select(Subscription).where(Subscription.organization_id.in_(org_ids))
        ).scalars():
            self._subscriptions[sub.organization_id] = sub
        for member_id, org_id, user_id, display_name in session.execute(
            select(
                OrganizationMember.id,
                OrganizationMember.organization_id,
                OrganizationMember.user_id,
                OrganizationMember.display_name,
            ).where(
                OrganizationMember.organization_id.in_(org_ids),
                OrganizationMember.user_id.in_(user_ids),
            )
        ).tuples():
            self._members[(org_id, user_id)] = (member_id, display_name)
        for user_id, name in session.execute(
            select(User.id, User.name).where(User.id.in_(user_ids))
        ).tuples():
            self._user_names[user_id] = name
        if location_ids:
            for location_id, name in session.execute(
                select(WorkLocation.id, WorkLocation.name).where(WorkLocation.id.in_(location_ids))
            ).tuples():
                self._location_names[location_id] = name

    def org_active(self, org: Organization) -> bool:
        """Не удалена и не в read-only (`suspended`/`canceled`). Нет строки
        подписки — активна (fail-open, как `require_active_subscription`)."""
        if org.is_deleted:
            return False
        sub = self._subscriptions.get(org.id)
        if sub is None:
            return True
        return compute_effective_status(sub, self._now) not in READ_ONLY_STATUSES

    def is_member(self, org_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        """Пользователь — участник организации сейчас (членство удаляется строкой,
        owner участником не бывает и орг-смен не начинает)."""
        return (org_id, user_id) in self._members

    def managers(self, org: Organization, *, exclude_user_id: uuid.UUID) -> list[uuid.UUID]:
        if org.id not in self._managers:
            self._managers[org.id] = manager_user_ids(self._session, org)
        return [user_id for user_id in self._managers[org.id] if user_id != exclude_user_id]

    def context(self, shift: Shift, org: Organization) -> _ShiftContext:
        member = self._members.get((org.id, shift.user_id))
        member_id, display_name = member if member is not None else (None, None)
        employee_name = display_name or self._user_names.get(shift.user_id) or "Сотрудник"
        location_name = (
            self._location_names.get(shift.work_location_id)
            if shift.work_location_id is not None
            else None
        )
        return _ShiftContext(
            shift=shift,
            org=org,
            tz=_org_timezone(org),
            employee_name=employee_name,
            employee_member_id=member_id,
            location_name=location_name,
        )


# --- Тексты -------------------------------------------------------------------


def reminder_text(ctx: _ShiftContext, checklist_name: str, now: datetime) -> tuple[str, str]:
    title = _truncate(f"Заполните чек-лист «{checklist_name}»", _TITLE_MAX_LENGTH)
    body = f"Смена с {ctx.start_text(now)}"
    if ctx.location_name is not None:
        body += f" · Точка «{ctx.location_name}»"
    return title, body


def overdue_text(ctx: _ShiftContext, checklist_name: str, now: datetime) -> tuple[str, str]:
    where = f"Точка «{ctx.location_name}», " if ctx.location_name is not None else ""
    body = (
        f"{ctx.employee_name} не выполнил чек-лист «{checklist_name}» — "
        f"{where}смена с {ctx.start_text(now)}"
    )
    return "Чек-лист не выполнен", body


def incomplete_text(
    ctx: _ShiftContext,
    checklist_names: Sequence[str],
    finished_at: datetime | None,
    now: datetime,
) -> tuple[str, str]:
    names = ", ".join(f"«{name}»" for name in checklist_names)
    where = f"Точка «{ctx.location_name}», " if ctx.location_name is not None else ""
    start = ctx.start_text(now)
    period = (
        f"смена {start}–{format_moment(finished_at, ctx.tz, now)}"
        if finished_at is not None
        else f"смена с {start}"
    )
    return (
        "Смена закрыта с невыполненными чек-листами",
        f"{ctx.employee_name}: {names} — {where}{period}",
    )


def _add_notifications(
    session: Session,
    user_ids: Iterable[uuid.UUID],
    *,
    org_id: uuid.UUID,
    type_: NotificationType,
    title: str,
    body: str,
    payload: dict[str, Any],
) -> int:
    allowed_ids = filter_allowed_user_ids_sync(session, org_id, user_ids, type_.value)
    count = 0
    for user_id in allowed_ids:
        session.add(
            Notification(
                user_id=user_id,
                organization_id=org_id,
                type=type_.value,
                title=title,
                body=body,
                payload=payload,
            )
        )
        count += 1
    return count


# --- R2. Отправка наступивших заданий -----------------------------------------


@dataclass(slots=True)
class DispatchStats:
    processed: int = 0
    sent: int = 0
    skipped: int = 0
    notifications: int = 0
    # Задания, обработка которых упала с исключением (из них помеченные
    # `skipped/error` входят и в `skipped`; непомеченные остались `pending`).
    errors: int = 0

    def add(self, other: "DispatchStats") -> None:
        self.processed += other.processed
        self.sent += other.sent
        self.skipped += other.skipped
        self.notifications += other.notifications
        self.errors += other.errors


def _skip_reason(
    job: ChecklistNotificationJob,
    instance: ChecklistInstance | None,
    shift: Shift | None,
    org: Organization | None,
    lookup: _Lookup,
) -> ChecklistNotificationSkipReason | None:
    """Причина пропуска в порядке ТЗ (R2) или `None` — задание отправляется.
    `not_member` — последним и только для напоминания сотруднику."""
    if job.rule_id is None:
        return ChecklistNotificationSkipReason.rule_deleted
    if instance is not None and instance.status == ChecklistInstanceStatus.completed:
        return ChecklistNotificationSkipReason.completed
    if (
        instance is None
        or shift is None
        or shift.status == ShiftStatus.finished
        or shift.is_deleted
    ):
        return ChecklistNotificationSkipReason.shift_finished
    if org is None or not lookup.org_active(org):
        return ChecklistNotificationSkipReason.org_inactive
    if job.recipient == ChecklistNotificationRecipient.employee and not lookup.is_member(
        org.id, shift.user_id
    ):
        return ChecklistNotificationSkipReason.not_member
    return None


def dispatch_due_jobs(
    session: Session,
    *,
    now: datetime | None = None,
    limit: int = DISPATCH_BATCH_SIZE,
) -> DispatchStats:
    """Обработать одну пачку наступивших `pending`-заданий (R2). Не коммитит.

    Задания выбираются `FOR UPDATE SKIP LOCKED`: конкурентный воркер пропускает
    строки, которые уже обрабатываются, а после коммита они не `pending` и в
    выборку не попадают. Пачка — одна транзакция вызывающего, но каждое задание
    обрабатывается в своём SAVEPOINT: исключение откатывает только его
    уведомления, задание помечается `skipped/error`, остальные задания пачки
    отрабатываются. Иначе одно «отравленное» задание вечно стояло бы в голове
    очереди и останавливало рассылку всем организациям."""
    now = now or datetime.now(UTC)
    jobs = list(
        session.execute(
            select(ChecklistNotificationJob)
            .where(
                ChecklistNotificationJob.status == ChecklistNotificationJobStatus.pending,
                ChecklistNotificationJob.due_at <= now,
            )
            .order_by(ChecklistNotificationJob.due_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    stats = DispatchStats(processed=len(jobs))
    if not jobs:
        return stats

    instances = {
        instance.id: instance
        for instance in session.execute(
            select(ChecklistInstance).where(
                ChecklistInstance.id.in_({job.checklist_instance_id for job in jobs})
            )
        ).scalars()
    }
    shifts = {
        shift.id: shift
        for shift in session.execute(
            select(Shift).where(Shift.id.in_({i.shift_id for i in instances.values()}))
        ).scalars()
    }
    lookup = _Lookup(session, shifts.values(), now)

    for job in jobs:
        # Идентификаторы — до SAVEPOINT: после его отката изменённые в нём
        # объекты истекают, а для лога и пометки нужны значения без загрузки.
        job_id, org_id = job.id, job.organization_id
        try:
            with session.begin_nested():
                sent = _process_job(session, job, instances, shifts, lookup, now)
        except Exception as exc:
            stats.errors += 1
            logger.error(
                "checklist_notification_job_failed",
                job_id=str(job_id),
                organization_id=str(org_id),
                **_error_fields(exc),
            )
            if _mark_job_failed(session, job, now, job_id=job_id, org_id=org_id):
                stats.skipped += 1
            continue
        if sent is None:
            stats.skipped += 1
        else:
            stats.sent += 1
            stats.notifications += sent

    session.flush()
    return stats


def _process_job(
    session: Session,
    job: ChecklistNotificationJob,
    instances: dict[uuid.UUID, ChecklistInstance],
    shifts: dict[uuid.UUID, Shift],
    lookup: _Lookup,
    now: datetime,
) -> int | None:
    """Отработать одно задание: отправить или пропустить с причиной. Возвращает
    число созданных уведомлений, `None` — задание пропущено."""
    instance = instances.get(job.checklist_instance_id)
    shift = shifts.get(instance.shift_id) if instance is not None else None
    org = (
        lookup.orgs.get(shift.organization_id)
        if shift is not None and shift.organization_id is not None
        else None
    )
    reason = _skip_reason(job, instance, shift, org, lookup)
    sent = 0
    if reason is None and instance is not None and shift is not None and org is not None:
        sent = _send_job(session, job, instance, shift, org, lookup, now)
        if sent == 0:
            reason = ChecklistNotificationSkipReason.no_recipients

    job.processed_at = now
    if reason is None:
        job.status = ChecklistNotificationJobStatus.sent
        return sent
    job.status = ChecklistNotificationJobStatus.skipped
    job.skip_reason = reason.value
    return None


def _mark_job_failed(
    session: Session,
    job: ChecklistNotificationJob,
    now: datetime,
    *,
    job_id: uuid.UUID,
    org_id: uuid.UUID,
) -> bool:
    """Пометить упавшее задание `skipped/error` в отдельном SAVEPOINT. Если и это
    не удалось — задание остаётся `pending` (повторится следующим тиком), но
    пачка продолжает обрабатываться. Идентификаторы для лога — от вызывающего:
    объект после отката SAVEPOINT мог истечь, чтение его полей — запрос к БД."""
    try:
        with session.begin_nested():
            job.status = ChecklistNotificationJobStatus.skipped
            job.skip_reason = ChecklistNotificationSkipReason.error.value
            job.processed_at = now
    except Exception as exc:
        logger.error(
            "checklist_notification_job_mark_failed",
            job_id=str(job_id),
            organization_id=str(org_id),
            **_error_fields(exc),
        )
        return False
    return True


def _error_fields(exc: Exception) -> dict[str, str]:
    """Тип исключения и место, где оно возникло, — без текста сообщения: в нём
    бывают параметры SQL с именами сотрудников и текстами уведомлений."""
    fields = {"error_type": type(exc).__name__}
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        frame = frames[-1]
        fields["error_at"] = f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}:{frame.name}"
    return fields


def _send_job(
    session: Session,
    job: ChecklistNotificationJob,
    instance: ChecklistInstance,
    shift: Shift,
    org: Organization,
    lookup: _Lookup,
    now: datetime,
) -> int:
    ctx = lookup.context(shift, org)
    payload = ctx.payload([(instance.id, instance.template_id)])
    if job.recipient == ChecklistNotificationRecipient.employee:
        title, body = reminder_text(ctx, instance.name, now)
        return _add_notifications(
            session,
            [shift.user_id],
            org_id=org.id,
            type_=NotificationType.checklist_reminder,
            title=title,
            body=body,
            payload=payload,
        )
    title, body = overdue_text(ctx, instance.name, now)
    return _add_notifications(
        session,
        lookup.managers(org, exclude_user_id=shift.user_id),
        org_id=org.id,
        type_=NotificationType.checklist_overdue,
        title=title,
        body=body,
        payload=payload,
    )


# --- R3. Смена закрыта с невыполненными обязательными -------------------------


@dataclass(frozen=True, slots=True)
class FinalizedInstance:
    """Экземпляр, который финализация только что перевела `pending → incomplete`
    (строка `UPDATE ... RETURNING`)."""

    id: uuid.UUID
    name: str
    template_id: uuid.UUID | None
    created_at: datetime


def notify_shift_checklists_incomplete(
    session: Session,
    shift_id: uuid.UUID,
    instances: Collection[FinalizedInstance],
    *,
    finished_at: datetime | None = None,
    now: datetime | None = None,
) -> int:
    """R3: по одному `checklist_incomplete` каждому руководителю со списком
    невыполненных чек-листов смены. Не коммитит; возвращает число уведомлений.

    Вызывать только с экземплярами, которые перешли в `incomplete` прямо сейчас:
    переход однократный, поэтому повторная финализация передаёт пустой список и
    дубля не будет. `finished_at` — момент закрытия, если вызывающий ещё не
    записал его в смену (ручное завершение и авто-финиш финализируют чек-листы
    до проставления `finished_at`)."""
    if not instances:
        return 0
    now = now or datetime.now(UTC)
    shift = session.get(Shift, shift_id)
    if shift is None or shift.organization_id is None or shift.is_deleted:
        return 0
    notify_enabled = session.execute(
        select(OrganizationSettings.checklist_incomplete_notify).where(
            OrganizationSettings.organization_id == shift.organization_id
        )
    ).scalar_one_or_none()
    if notify_enabled is False:  # нет строки настроек — как server_default (true)
        return 0

    lookup = _Lookup(session, [shift], now)
    org = lookup.orgs.get(shift.organization_id)
    if org is None or not lookup.org_active(org):
        return 0
    recipients = lookup.managers(org, exclude_user_id=shift.user_id)
    if not recipients:
        return 0

    ordered = sorted(instances, key=lambda i: (i.created_at, i.name))
    ctx = lookup.context(shift, org)
    title, body = incomplete_text(
        ctx,
        [instance.name for instance in ordered],
        finished_at if finished_at is not None else shift.finished_at,
        now,
    )
    count = _add_notifications(
        session,
        recipients,
        org_id=org.id,
        type_=NotificationType.checklist_incomplete,
        title=title,
        body=body,
        payload=ctx.payload([(instance.id, instance.template_id) for instance in ordered]),
    )
    session.flush()
    logger.info(
        "checklist_incomplete_notified",
        shift_id=str(shift_id),
        recipients=count,
        checklists=len(ordered),
    )
    return count


def notify_shift_checklists_incomplete_safely(
    session: Session,
    shift_id: uuid.UUID,
    instances: Collection[FinalizedInstance],
    *,
    finished_at: datetime | None = None,
    now: datetime | None = None,
) -> int:
    """R3 в своём SAVEPOINT — точка вызова для всех путей закрытия смены.

    Уведомление вторично к закрытию: исключение в R3 откатывает только его
    (SAVEPOINT), пишется `checklist_incomplete_notify_failed`, а закрытие смены
    и финализация чек-листов проходят. Без изоляции сбой валил бы `finish_shift`
    (500 сотруднику) и откатывал Beat-авто-финиш и финализацию окна дозаполнения
    по всей платформе каждую минуту. Async-путь вызывает эту функцию через
    `AsyncSession.run_sync`."""
    if not instances:
        return 0
    # Отложенные изменения вызывающего — до SAVEPOINT и вне перехвата: их сбой —
    # сбой основной операции, а не уведомления.
    session.flush()
    organization_id: uuid.UUID | None = None
    try:
        with session.begin_nested():
            shift = session.get(Shift, shift_id)
            organization_id = shift.organization_id if shift is not None else None
            return notify_shift_checklists_incomplete(
                session, shift_id, instances, finished_at=finished_at, now=now
            )
    except Exception as exc:
        logger.error(
            "checklist_incomplete_notify_failed",
            shift_id=str(shift_id),
            organization_id=str(organization_id) if organization_id is not None else None,
            **_error_fields(exc),
        )
        return 0
