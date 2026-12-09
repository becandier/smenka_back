"""Устройства пользователя для push через FCM (`web_push`).

Одна строка — один FCM registration token (`getToken` на клиенте). Токен —
секрет-подобные данные: владелец токена может слать push, поэтому полный токен не
попадает в логи и ответы API (в логах — `device_id`).
"""

import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.app.core.database import Base

# Лимит устройств на пользователя: регистрация 11-го вытесняет устройство с самым
# старым `last_seen_at`.
MAX_DEVICES_PER_USER = 10
# Длина токена на входе API (`422 VALIDATION_ERROR` вне диапазона).
MAX_TOKEN_LENGTH = 4096
MAX_USER_AGENT_LENGTH = 512


class PushApp(enum.StrEnum):
    """Какое приложение подписалось."""

    mobile = "mobile"
    admin = "admin"


class PushPlatform(enum.StrEnum):
    """Платформа клиента. Пока приходит только `web`; `android`/`ios` — задел под
    нативные сборки."""

    web = "web"
    android = "android"
    ios = "ios"


class PushDevice(Base):
    __tablename__ = "push_devices"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )
    token: Mapped[str] = mapped_column(Text)
    app: Mapped[PushApp] = mapped_column(Enum(PushApp, name="push_device_app"))
    platform: Mapped[PushPlatform] = mapped_column(Enum(PushPlatform, name="push_device_platform"))
    user_agent: Mapped[str | None] = mapped_column(String(MAX_USER_AGENT_LENGTH), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
    )
    last_success_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Мониторинг: подряд неудачных прогонов с временной ошибкой FCM (QUOTA_EXCEEDED,
    # UNAVAILABLE, INTERNAL, таймаут) и время последней. Успех обнуляет счётчик.
    # Временные ошибки устройство не удаляют: удаление — только по ответу FCM о
    # самом токене и плановой очисткой по `last_seen_at`.
    failure_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# Уникальность токена — по md5, а не по самому тексту: токен допускается до 4096
# символов, а строка btree-индекса ограничена ~2700 байтами. Поиск и upsert по токену
# идут через то же выражение `md5(token)` (services/push_device.py), иначе индекс не
# используется.
TOKEN_KEY = func.md5(PushDevice.token)
Index("uq_push_devices_token_md5", TOKEN_KEY, unique=True)
