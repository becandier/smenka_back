import enum
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.app.core.database import Base


class NotificationType(enum.StrEnum):
    """Известные типы уведомлений.

    Колонка `notifications.type` — обычный VARCHAR без CHECK-ограничения (см.
    backend.md фичи notifications): новый тип, добавленный будущим
    производителем событий, не требует миграции схемы. Этот enum — только
    типобезопасность вызовов `create_notification` внутри бэка, не источник
    правды для БД.
    """

    test_assigned = "test_assigned"
    shift_manual_changed = "shift_manual_changed"
    payroll_adjustment_changed = "payroll_adjustment_changed"
    penalty_changed = "penalty_changed"  # сотруднику: штраф назначен/изменён/снят/восстановлен
    subscription_expiring = "subscription_expiring"
    subscription_suspended = "subscription_suspended"
    # checklist_notifications
    checklist_reminder = "checklist_reminder"  # сотруднику: чек-лист не заполнен
    checklist_overdue = "checklist_overdue"  # руководителям: сотрудник не выполнил
    checklist_incomplete = "checklist_incomplete"  # руководителям: смена закрыта


class NotificationGroup(enum.StrEnum):
    """Группы событий для личных настроек уведомлений (`notification_preferences`).

    Порядок элементов определяет канонический порядок `available_groups` в API
    и порядок нормализации `disabled_groups` в БД.
    """

    manager_checklists = "manager_checklists"
    subscription = "subscription"
    employee_checklists = "employee_checklists"
    employee_shifts = "employee_shifts"
    employee_tests = "employee_tests"
    employee_adjustments = "employee_adjustments"
    employee_penalties = "employee_penalties"


TYPE_TO_GROUP: dict[str, NotificationGroup] = {
    NotificationType.checklist_overdue.value: NotificationGroup.manager_checklists,
    NotificationType.checklist_incomplete.value: NotificationGroup.manager_checklists,
    NotificationType.subscription_expiring.value: NotificationGroup.subscription,
    NotificationType.subscription_suspended.value: NotificationGroup.subscription,
    NotificationType.checklist_reminder.value: NotificationGroup.employee_checklists,
    NotificationType.shift_manual_changed.value: NotificationGroup.employee_shifts,
    NotificationType.test_assigned.value: NotificationGroup.employee_tests,
    NotificationType.payroll_adjustment_changed.value: NotificationGroup.employee_adjustments,
    NotificationType.penalty_changed.value: NotificationGroup.employee_penalties,
}


class NotificationPushStatus(enum.StrEnum):
    """Отметка отправки push (`web_push`).

    `pending` — ждёт обработки Beat-задачей `dispatch_push_notifications`;
    `sent` — сообщения переданы в FCM (по одному на устройство получателя);
    `skipped` — push не отправлялся: выключен, уведомление устарело, нет устройств
    или сбой подготовки. `NULL` — уведомления, созданные до фичи: не пушатся никогда.
    """

    pending = "pending"
    sent = "sent"
    skipped = "skipped"


class Notification(Base):
    """Уведомление пользователя: лента (pull) и push через FCM (`web_push`).

    Получатель — `User`, а не `OrganizationMember`: работает и для сотрудника
    в организации, и для персонального режима. `organization_id` — контекст
    события (null для платформенных/персональных уведомлений).

    Push не завязан на код создания: новая строка получает `push_status='pending'`
    по умолчанию колонки, а Beat-задача видит только закоммиченные строки.
    """

    __tablename__ = "notifications"
    __table_args__ = (
        # Лента пользователя: created_at DESC — самые свежие сверху.
        Index("ix_notifications_user_created", "user_id", text("created_at DESC")),
        # Фильтр ленты по организации (GET /notifications?organization_id=...).
        Index(
            "ix_notifications_user_org_created",
            "user_id",
            "organization_id",
            text("created_at DESC"),
        ),
        # Счётчик непрочитанных / фильтр unread=true.
        Index("ix_notifications_user_unread", "user_id", "is_read"),
        # Выборка push-задачи: только ожидающие отправки, старые первыми.
        Index(
            "ix_notifications_push_pending",
            "created_at",
            postgresql_where=text("push_status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
    )
    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
    )
    type: Mapped[str] = mapped_column(String(48))
    title: Mapped[str] = mapped_column(String(255))
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
    )
    # web_push: наружу (GET /notifications) не отдаются.
    push_status: Mapped[NotificationPushStatus | None] = mapped_column(
        Enum(NotificationPushStatus, name="notification_push_status"),
        nullable=True,
        default=NotificationPushStatus.pending,
        server_default=NotificationPushStatus.pending.value,
    )
    push_processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
