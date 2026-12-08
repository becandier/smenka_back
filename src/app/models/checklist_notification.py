"""Уведомления по чек-листам (`checklist_notifications`).

`ChecklistNotificationRule` — правило шаблона чек-листа: «через N минут после
начала смены / за N минут до конца графика напомнить сотруднику или сообщить
руководителям, если чек-лист не выполнен».

`ChecklistNotificationJob` — снимок правила для конкретного экземпляра
чек-листа, создаётся на старте смены (по аналогии с экземплярами чек-листов) и
отрабатывается Celery-задачей `dispatch_checklist_notifications`. Изменение
правила уже созданные задания не трогает; удаление правила обнуляет `rule_id`
(FK `ON DELETE SET NULL`), и задание при обработке уходит в
`skipped/rule_deleted`.
"""

import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy import (
    text as sa_text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.app.core.database import Base

MAX_NOTIFICATION_RULES_PER_TEMPLATE = 5
MIN_NOTIFICATION_OFFSET_MINUTES = 1
MAX_NOTIFICATION_OFFSET_MINUTES = 1440


class ChecklistNotificationAnchor(enum.StrEnum):
    """От чего отсчитывать `offset_minutes`."""

    after_start = "after_start"  # после начала смены (план, при опоздании — факт)
    before_end = "before_end"  # до планового конца графика


class ChecklistNotificationRecipient(enum.StrEnum):
    employee = "employee"  # сотрудник смены
    managers = "managers"  # руководители (owner, admin, профиль с checklist_instances)


class ChecklistNotificationJobStatus(enum.StrEnum):
    pending = "pending"
    sent = "sent"
    skipped = "skipped"


class ChecklistNotificationSkipReason(enum.StrEnum):
    """Значения `checklist_notification_jobs.skip_reason` (VARCHAR(32), не enum БД)."""

    completed = "completed"
    shift_finished = "shift_finished"
    rule_deleted = "rule_deleted"
    org_inactive = "org_inactive"
    no_recipients = "no_recipients"
    # Только для `recipient=employee`: сотрудник смены больше не участник
    # организации (удалён) — напоминание ему не нужно; руководителям по такой
    # смене слать можно.
    not_member = "not_member"
    # Обработка задания упала с исключением: откачено только оно (свой SAVEPOINT),
    # остальные задания пачки отработаны. Колонка VARCHAR — миграция не нужна.
    error = "error"


def _anchor_enum() -> Enum:
    return Enum(ChecklistNotificationAnchor, name="checklist_notification_anchor")


def _recipient_enum() -> Enum:
    return Enum(ChecklistNotificationRecipient, name="checklist_notification_recipient")


class ChecklistNotificationRule(Base):
    __tablename__ = "checklist_notification_rules"
    __table_args__ = (
        CheckConstraint(
            f"offset_minutes BETWEEN {MIN_NOTIFICATION_OFFSET_MINUTES} "
            f"AND {MAX_NOTIFICATION_OFFSET_MINUTES}",
            name="ck_checklist_notification_rules_offset_minutes",
        ),
        # DEFERRABLE INITIALLY DEFERRED: PATCH шаблона обновляет правила на месте
        # по `id`, и обмен значениями двух правил в одном запросе при немедленной
        # проверке упал бы на промежуточном состоянии. Дубли во входном списке
        # отсекает сервис (422 CHECKLIST_NOTIFICATION_RULE_DUPLICATE) — ограничение
        # здесь страховка на уровне БД.
        UniqueConstraint(
            "template_id",
            "anchor",
            "offset_minutes",
            "recipient",
            name="uq_checklist_notification_rule",
            deferrable=True,
            initially="DEFERRED",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    template_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("checklist_templates.id", ondelete="CASCADE"),
        index=True,
    )
    anchor: Mapped[ChecklistNotificationAnchor] = mapped_column(_anchor_enum())
    offset_minutes: Mapped[int] = mapped_column(Integer)
    recipient: Mapped[ChecklistNotificationRecipient] = mapped_column(_recipient_enum())
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class ChecklistNotificationJob(Base):
    __tablename__ = "checklist_notification_jobs"
    __table_args__ = (
        # Выборка Beat-задачи: только ожидающие отправки, по сроку.
        Index(
            "ix_checklist_notification_jobs_pending_due_at",
            "due_at",
            postgresql_where=sa_text("status = 'pending'"),
        ),
        # Одно задание на правило и экземпляр. Удалённое правило (`rule_id IS NULL`)
        # из уникальности выпадает.
        Index(
            "uq_checklist_notification_job_instance_rule",
            "checklist_instance_id",
            "rule_id",
            unique=True,
            postgresql_where=sa_text("rule_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        # Под `ON DELETE CASCADE` при удалении организации.
        index=True,
    )
    checklist_instance_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("checklist_instances.id", ondelete="CASCADE"),
        index=True,
    )
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("checklist_notification_rules.id", ondelete="SET NULL"),
        nullable=True,
        # Под `ON DELETE SET NULL` при удалении правила — без индекса каждое
        # удаление правила сканировало бы всю таблицу заданий.
        index=True,
    )
    recipient: Mapped[ChecklistNotificationRecipient] = mapped_column(_recipient_enum())
    anchor: Mapped[ChecklistNotificationAnchor] = mapped_column(_anchor_enum())
    offset_minutes: Mapped[int] = mapped_column(Integer)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[ChecklistNotificationJobStatus] = mapped_column(
        Enum(ChecklistNotificationJobStatus, name="checklist_notification_job_status"),
        default=ChecklistNotificationJobStatus.pending,
        server_default=sa_text("'pending'"),
    )
    skip_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
    )
