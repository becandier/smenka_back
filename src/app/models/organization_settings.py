import uuid
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, ForeignKey, Integer
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.app.core.database import Base

if TYPE_CHECKING:
    from src.app.models.organization import Organization

# checklist_grace_period: дефолт окна дозаполнения чек-листа после закрытия
# смены (минуты). Используется и как server_default колонки, и как фолбэк в
# сервисном слое/Celery-задачах для организаций без строки настроек — по
# аналогии с auto_finish_by_schedule (см. tasks/shifts.py).
DEFAULT_CHECKLIST_GRACE_MINUTES = 30


class OrganizationSettings(Base):
    __tablename__ = "organization_settings"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        unique=True,
        index=True,
    )
    geo_check_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    require_work_location: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
    )
    max_pause_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_pauses_per_shift: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # --- work_schedules ---
    auto_finish_by_schedule: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
    )
    require_schedule: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
    )
    late_tolerance_minutes: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
    )
    overtime_request_days: Mapped[int] = mapped_column(
        Integer,
        default=7,
        server_default="7",
    )
    # --- schedule_window_enforcement ---
    early_start_minutes: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
    )
    # --- checklist_grace_period ---
    checklist_grace_minutes: Mapped[int] = mapped_column(
        Integer,
        default=DEFAULT_CHECKLIST_GRACE_MINUTES,
        server_default=str(DEFAULT_CHECKLIST_GRACE_MINUTES),
    )
    # --- checklist_notifications ---
    # Уведомлять руководителей, когда смена закрыта с невыполненным обязательным
    # чек-листом (R3). Строки настроек нет → считаем true, как server_default.
    checklist_incomplete_notify: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
    )

    organization: Mapped["Organization"] = relationship(back_populates="settings")
