"""oauth_unverified_link: email пользователей уникален без учёта регистра

Revision ID: d4f7a2c9e315
Revises: a7b8c9d0e1f2
Create Date: 2026-12-09 15:00:00.000000+00:00

- Проверка дубликатов по `lower(email)`: если они есть, миграция падает с
  понятной ошибкой (число адресов и id пользователей, без самих адресов),
  данные не трогаются. Дубликаты разбираются вручную.
- Email в смешанном регистре приводится к нижнему: сервисы с этой версии
  пишут и ищут email в нижнем регистре (`services/auth.normalize_email`).
- Неуникальный `ix_users_email_lower` заменяется уникальным частичным
  `uq_users_email_lower (lower(email)) WHERE email IS NOT NULL`. Строится
  обычным CREATE INDEX: таблица пользователей небольшая, блокировку записи
  на время построения ограничивает `lock_timeout`. Новый индекс создаётся
  ДО удаления старого: DROP INDEX берёт ACCESS EXCLUSIVE на `users` до конца
  транзакции, поэтому он идёт последним и не держит чтение на время
  построения. Downgrade — в зеркальном порядке.

Downgrade возвращает неуникальный `ix_users_email_lower`. Исходный регистр
email не восстанавливается: он не сохраняется, а нижний регистр со старым
кодом совместим (вход и OAuth и раньше сравнивали `lower(email)`).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4f7a2c9e315"
down_revision: str | None = "a7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    bind = op.get_bind()
    duplicates = bind.execute(
        sa.text(
            "SELECT array_agg(id::text ORDER BY created_at) AS user_ids "
            "FROM users WHERE email IS NOT NULL "
            "GROUP BY lower(email) HAVING count(*) > 1"
        )
    ).all()
    if duplicates:
        groups = "; ".join(", ".join(row.user_ids) for row in duplicates)
        msg = (
            f"Миграция users_email_lower_unique остановлена: {len(duplicates)} email "
            "совпадают без учёта регистра у разных пользователей. Объедините или "
            "переименуйте эти учётки вручную и повторите миграцию. Группы id "
            f"пользователей: {groups}"
        )
        raise RuntimeError(msg)

    op.execute("UPDATE users SET email = lower(email) WHERE email <> lower(email)")
    op.create_index(
        "uq_users_email_lower",
        "users",
        [sa.text("lower(email)")],
        unique=True,
        postgresql_where=sa.text("email IS NOT NULL"),
    )
    op.drop_index("ix_users_email_lower", table_name="users")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_index(
        "ix_users_email_lower",
        "users",
        [sa.text("lower(email)")],
        unique=False,
    )
    op.drop_index("uq_users_email_lower", table_name="users")
