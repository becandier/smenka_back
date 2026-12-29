"""notification_preferences: настройки уведомлений по организациям и индекс ленты

Revision ID: f8a1b2c3d4e5
Revises: b5d1e7a3c902
Create Date: 2026-12-29 19:00:00.000000+00:00

- `user_notification_preferences` — opt-out настройки уведомлений пользователя в
  разрезе организации (`enabled` + `disabled_groups` JSONB, FK на `users` и
  `organizations` с `ON DELETE CASCADE`, `uq_user_notification_pref_user_org` и
  `ix_user_notification_pref_org_user`). Backfill не требуется: отсутствие строки
  означает, что все уведомления включены.
- `ix_notifications_user_org_created` на `notifications (user_id, organization_id,
  created_at DESC)` — под фильтр ленты `GET /notifications?organization_id=...`.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f8a1b2c3d4e5"
down_revision: str | None = "b5d1e7a3c902"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "user_notification_preferences",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "disabled_groups",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id",
            "organization_id",
            name="uq_user_notification_pref_user_org",
        ),
    )
    op.create_index(
        "ix_user_notification_pref_org_user",
        "user_notification_preferences",
        ["organization_id", "user_id"],
    )
    op.create_index(
        "ix_notifications_user_org_created",
        "notifications",
        ["user_id", "organization_id", sa.text("created_at DESC")],
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index("ix_notifications_user_org_created", table_name="notifications")
    op.drop_index(
        "ix_user_notification_pref_org_user",
        table_name="user_notification_preferences",
    )
    op.drop_table("user_notification_preferences")
