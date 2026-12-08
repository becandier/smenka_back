"""checklist_notifications: правила уведомлений шаблона, задания-снимки, настройка

Revision ID: e1f2a3b4c5d6
Revises: c7d8e9f00014
Create Date: 2026-12-08 00:00:00.000000+00:00

- `checklist_notification_rules` — до 5 правил на шаблон чек-листа (лимит держит
  сервис), CHECK `offset_minutes BETWEEN 1 AND 1440`, UNIQUE
  `(template_id, anchor, offset_minutes, recipient)` DEFERRABLE INITIALLY DEFERRED
  (обновление правил на месте с обменом значений в одном PATCH).
- `checklist_notification_jobs` — задания по экземплярам чек-листов, создаются на
  старте смены; частичный индекс `(due_at) WHERE status = 'pending'` под Beat-задачу,
  частичный UNIQUE `(checklist_instance_id, rule_id) WHERE rule_id IS NOT NULL`.
- Enum-типы `checklist_notification_anchor`, `checklist_notification_recipient`
  (общий для обеих таблиц), `checklist_notification_job_status`.
- `organization_settings.checklist_incomplete_notify BOOLEAN NOT NULL DEFAULT true`.

Только аддитивно, seed не нужен. Таблицы новые и пустые — индексы создаются
обычным CREATE INDEX без блокировки чужих данных.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e1f2a3b4c5d6"
down_revision: str | None = "c7d8e9f00014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

anchor_enum = postgresql.ENUM(
    "after_start", "before_end", name="checklist_notification_anchor", create_type=False
)
recipient_enum = postgresql.ENUM(
    "employee", "managers", name="checklist_notification_recipient", create_type=False
)
job_status_enum = postgresql.ENUM(
    "pending", "sent", "skipped", name="checklist_notification_job_status", create_type=False
)


def upgrade() -> None:
    # Не висеть за чужими блокировками на `checklist_templates`/`checklist_instances`/
    # `organizations` (FK) и `organization_settings` (ADD COLUMN): при занятой
    # таблице миграция падает через 5 с, а не держит очередь запросов за собой.
    op.execute("SET LOCAL lock_timeout = '5s'")
    bind = op.get_bind()
    anchor_enum.create(bind, checkfirst=True)
    recipient_enum.create(bind, checkfirst=True)
    job_status_enum.create(bind, checkfirst=True)

    op.create_table(
        "checklist_notification_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("template_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("anchor", anchor_enum, nullable=False),
        sa.Column("offset_minutes", sa.Integer(), nullable=False),
        sa.Column("recipient", recipient_enum, nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "offset_minutes BETWEEN 1 AND 1440",
            name="ck_checklist_notification_rules_offset_minutes",
        ),
        sa.ForeignKeyConstraint(["template_id"], ["checklist_templates.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "template_id",
            "anchor",
            "offset_minutes",
            "recipient",
            name="uq_checklist_notification_rule",
            deferrable=True,
            initially="DEFERRED",
        ),
    )
    op.create_index(
        "ix_checklist_notification_rules_template_id",
        "checklist_notification_rules",
        ["template_id"],
    )

    op.create_table(
        "checklist_notification_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("checklist_instance_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rule_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("recipient", recipient_enum, nullable=False),
        sa.Column("anchor", anchor_enum, nullable=False),
        sa.Column("offset_minutes", sa.Integer(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "status",
            job_status_enum,
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("skip_reason", sa.String(length=32), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["checklist_instance_id"], ["checklist_instances.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["rule_id"], ["checklist_notification_rules.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_checklist_notification_jobs_organization_id",
        "checklist_notification_jobs",
        ["organization_id"],
    )
    op.create_index(
        "ix_checklist_notification_jobs_checklist_instance_id",
        "checklist_notification_jobs",
        ["checklist_instance_id"],
    )
    op.create_index(
        "ix_checklist_notification_jobs_rule_id",
        "checklist_notification_jobs",
        ["rule_id"],
    )
    op.create_index(
        "ix_checklist_notification_jobs_pending_due_at",
        "checklist_notification_jobs",
        ["due_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "uq_checklist_notification_job_instance_rule",
        "checklist_notification_jobs",
        ["checklist_instance_id", "rule_id"],
        unique=True,
        postgresql_where=sa.text("rule_id IS NOT NULL"),
    )

    op.add_column(
        "organization_settings",
        sa.Column(
            "checklist_incomplete_notify",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("organization_settings", "checklist_incomplete_notify")

    op.drop_index(
        "uq_checklist_notification_job_instance_rule",
        table_name="checklist_notification_jobs",
    )
    op.drop_index(
        "ix_checklist_notification_jobs_pending_due_at",
        table_name="checklist_notification_jobs",
    )
    op.drop_index(
        "ix_checklist_notification_jobs_rule_id",
        table_name="checklist_notification_jobs",
    )
    op.drop_index(
        "ix_checklist_notification_jobs_checklist_instance_id",
        table_name="checklist_notification_jobs",
    )
    op.drop_index(
        "ix_checklist_notification_jobs_organization_id",
        table_name="checklist_notification_jobs",
    )
    op.drop_table("checklist_notification_jobs")

    op.drop_index(
        "ix_checklist_notification_rules_template_id",
        table_name="checklist_notification_rules",
    )
    op.drop_table("checklist_notification_rules")

    bind = op.get_bind()
    job_status_enum.drop(bind, checkfirst=True)
    recipient_enum.drop(bind, checkfirst=True)
    anchor_enum.drop(bind, checkfirst=True)
