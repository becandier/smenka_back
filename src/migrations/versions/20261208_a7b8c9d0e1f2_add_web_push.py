"""web_push: устройства FCM и отметка отправки push в notifications

Revision ID: a7b8c9d0e1f2
Revises: e1f2a3b4c5d6
Create Date: 2026-12-08 12:00:00.000000+00:00

- `push_devices` — FCM registration token'ы пользователя (до 10 на пользователя,
  лимит держит сервис). Уникальность токена — индекс `md5(token)`: токен до 4096
  символов не помещается в строку btree-индекса.
- Enum-типы `push_device_app`, `push_device_platform`, `notification_push_status`.
- `notifications.push_status` / `push_processed_at`. Колонка добавляется без
  DEFAULT, и только потом получает DEFAULT 'pending': существующие строки остаются
  NULL и не пушатся никогда, новые получают 'pending'. Оба шага — изменение только
  каталога, без перезаписи таблицы.
- Частичный индекс `ix_notifications_push_pending (created_at) WHERE push_status =
  'pending'` — выборка Beat-задачи. Строится обычным CREATE INDEX: в момент миграции
  подходящих строк нет, таблица уведомлений небольшая, а блокировку записи на время
  построения ограничивает `lock_timeout`.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a7b8c9d0e1f2"
down_revision: str | None = "e1f2a3b4c5d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

app_enum = postgresql.ENUM("mobile", "admin", name="push_device_app", create_type=False)
platform_enum = postgresql.ENUM(
    "web", "android", "ios", name="push_device_platform", create_type=False
)
push_status_enum = postgresql.ENUM(
    "pending", "sent", "skipped", name="notification_push_status", create_type=False
)


def upgrade() -> None:
    # Не висеть за чужими блокировками на `notifications` (ADD COLUMN, CREATE INDEX)
    # и `users` (FK): при занятой таблице миграция падает через 5 с, а не держит
    # очередь запросов за собой.
    op.execute("SET LOCAL lock_timeout = '5s'")
    bind = op.get_bind()
    app_enum.create(bind, checkfirst=True)
    platform_enum.create(bind, checkfirst=True)
    push_status_enum.create(bind, checkfirst=True)

    op.create_table(
        "push_devices",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("token", sa.Text(), nullable=False),
        sa.Column("app", app_enum, nullable=False),
        sa.Column("platform", platform_enum, nullable=False),
        sa.Column("user_agent", sa.String(length=512), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_push_devices_user_id", "push_devices", ["user_id"])
    op.create_index(
        "uq_push_devices_token_md5",
        "push_devices",
        [sa.text("md5(token)")],
        unique=True,
    )

    op.add_column("notifications", sa.Column("push_status", push_status_enum, nullable=True))
    op.alter_column("notifications", "push_status", server_default="pending")
    op.add_column(
        "notifications",
        sa.Column("push_processed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_notifications_push_pending",
        "notifications",
        ["created_at"],
        postgresql_where=sa.text("push_status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_notifications_push_pending", table_name="notifications")
    op.drop_column("notifications", "push_processed_at")
    op.drop_column("notifications", "push_status")

    op.drop_index("uq_push_devices_token_md5", table_name="push_devices")
    op.drop_index("ix_push_devices_user_id", table_name="push_devices")
    op.drop_table("push_devices")

    bind = op.get_bind()
    push_status_enum.drop(bind, checkfirst=True)
    platform_enum.drop(bind, checkfirst=True)
    app_enum.drop(bind, checkfirst=True)
